"""R6.7, amended 2026-12-22: one count and one digest first, and pages only when they differ.

The matrix runs the real judging code of both sides over made-up rows, below TLS. The wire is tests/test_cross_duplex.py's.
"""
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import TestCase, mock

from floati import cross_session as session
from floati.cross_delivery import most_messages, smallest_message, validate_outbound
from floati.cross_reserve import Budget, ControlState, PAIR_DATA_BUDGET, _data_charge
from floati.errors import ProtocolRefusal
from floati.framing import encode_frame


PAIR, IN = "6e5adfd61c91fc7e638d59c5355fde1e", "S-to-T"
SCOPE = {"enable_id": "a" * 32, "enable_generation": 1, "pair_id": PAIR}
HISTORY = "cross_delivery_history_lost"


def witness(number, salt=""):
    return session.digest(f"{salt}{number}".encode())


def inbound(number, **changes):
    return dict(SCOPE, kind="remote_inbound", id=f"in-{number}", direction=IN, delivery_seq=number,
                receipt_digest=witness(number), receipt_id=f"rcpt-{number}", envelope_digest=witness(number, "e"), **changes)


def sent(number, *, receipted=True):
    row = dict(SCOPE, kind="remote_outbound", id=f"out-{number}", direction=IN, delivery_seq=number,
               envelope_digest=witness(number, "e"))
    receipt = dict(SCOPE, kind="remote_peer_receipt", id=f"r-{number}", direction=IN, delivery_seq=number,
                   receipt_digest=witness(number))
    return [row, receipt] if receipted else [row]


def pruned(frontier, digest="f" * 64):
    return dict(SCOPE, kind="cross_prune_checkpoint", id=f"p-{frontier}", direction=IN, frontier=frontier,
                checkpoint_digest=digest, exceptions=[])


def consumer(rows, *, incoming):
    """One side's judging state over `rows`, with every row it publishes kept."""
    side = object.__new__(session._Consumer)
    side.scope, side.published, side.views = dict(SCOPE), [], 0
    side.incoming, side.outgoing = (IN, "T-to-S") if incoming else ("T-to-S", IN)
    side.permit = side.permit_out = None
    side.summed = side.offered = side.offered_out = False
    records = [dict(row, seq=n) for n, row in enumerate(rows, 1)]

    def publish(row):
        side.published.append(row)
        records.append(dict(row, seq=len(records) + 1))
        return SimpleNamespace(status="committed", code=None, seq=len(records), record_id=row["id"])

    @contextmanager
    def frame(opened, verb):
        side.views += 1
        yield "journal", records, None, publish

    side.records, side.owed, side.admitted, side.unacked = records, [], (0, None), set()
    side.waits = []
    side.journal = SimpleNamespace(ingress_frame=frame, stopping=lambda: False, wait_spent=lambda: side.waits.append("short"))
    side.session = SimpleNamespace(opened=None)
    return side


def offered(rows):
    header, pages, identity = session._inventory_pages(consumer(rows, incoming=False), rows)
    summary = session._summary(header, pages)
    return dict(header, **summary, t="reconcile", phase="summary", scan_id=session._summary_id(header, summary)), header, pages, identity


def signed(frame, **changes):
    """The same summary with fields changed, and its identity made right again."""
    frame = dict(frame, **changes)
    header, summary = session._pick(frame, session._HEADER), session._pick(frame, session._SUMMARY)
    return dict(frame, scan_id=session._summary_id(header, summary))


class SummaryTests(TestCase):
    def judge(self, sender, receiver, **changes):
        frame = offered(sender)[0]
        side = consumer(receiver, incoming=True)
        return side.summary(signed(frame, **changes) if changes else frame), side

    def equal(self, sender, receiver):
        reply, side = self.judge(sender, receiver)
        self.assertEqual("checked", reply["phase"])
        self.assertIsNotNone(side.permit)
        self.assertEqual([], side.published, "an equal history wrote a row")
        return reply, side

    def differs(self, sender, receiver, **changes):
        reply, side = self.judge(sender, receiver, **changes)
        self.assertEqual({"t", "phase", "pair_id", "direction", "scan_id"}, set(reply))
        self.assertEqual(("compare", None, []), (reply["phase"], side.permit, side.published))
        return side

    def test_equal_history_of_any_length_is_one_frame_with_no_row(self):
        for count in (0, 1, 256, 257, 1000):
            with self.subTest(receipts=count):
                sender = [row for n in range(1, count + 1) for row in sent(n)]
                reply, side = self.equal(sender, [inbound(n) for n in range(1, count + 1)] or [dict(SCOPE, kind="cross_optin", id="x")])
                self.assertEqual(("current", 0, None), (reply["state"], reply["frontier"], reply["checkpoint_digest"]))
                self.assertLess(len(encode_frame(offered(sender)[0])), 500)

    def test_a_permit_ends_when_anything_it_stood_on_is_gone(self):
        """R12 Am5.8, the independent review's F5. Each case takes back rows that came after the permit itself."""
        def refused(side):
            with self.assertRaises(ProtocolRefusal) as caught:
                side.check_permit("journal", side.records)
            self.assertEqual(HISTORY, caught.exception.code)

        def acknowledged(side, number):
            row = inbound(number)
            side.acknowledge(dict(t="receipt_ack", pair_id=PAIR, direction=IN, seq=number,
                                  receipt_id=row["receipt_id"], receipt_digest=row["receipt_digest"]))

        with self.subTest("another stream's message, seen at the last look"):
            side = self.equal(sent(1), [inbound(1)])[1]
            side.records.append(dict(inbound(2), seq=2))
            side.check_permit("journal", side.records)
            side.records.pop()
            refused(side)
        with self.subTest("the confirmation this stream has just written"):
            side = self.equal(sent(1), [inbound(1)])[1]
            acknowledged(side, 1)
            side.records.pop()
            refused(side)
        with self.subTest("the same place holds another row"):
            side = self.equal(sent(1), [inbound(1)])[1]
            acknowledged(side, 1)
            side.records[-1] = dict(side.records[-1], id="another")
            refused(side)
        with self.subTest("nothing is gone"):
            side = self.equal(sent(1), [inbound(1)])[1]
            acknowledged(side, 1)
            side.check_permit("journal", side.records)
            side.check_permit("journal", side.records)

    def test_the_permit_is_bound_to_the_one_view_that_was_compared(self):
        rows = [inbound(1), inbound(2)]
        _, side = self.equal(sent(1) + sent(2), rows)
        self.assertEqual(1, side.views)
        self.assertEqual(("journal", 2, session.digest(encode_frame(dict(rows[1], seq=2)))), side.permit)

    def test_what_is_open_or_newer_does_not_count(self):
        # 2 arrived but its receipt was lost, 3 never arrived, and 4 came in on another stream after the sender looked.
        sender = sent(1) + sent(2, receipted=False) + sent(3, receipted=False)
        reply, side = self.equal(sender, [inbound(1), inbound(2), inbound(4)])
        self.assertEqual("checked", reply["phase"])

    def test_each_difference_alone_asks_for_the_pages(self):
        sender = [row for n in range(1, 6) for row in sent(n)]
        whole = [inbound(n) for n in range(1, 6)]
        cases = {
            "a row is missing": whole[:2] + whole[3:], "all rows are missing": [dict(SCOPE, kind="cross_optin", id="x")],
            "a receipt changed": whole[:2] + [dict(whole[2], receipt_digest="0" * 64)] + whole[3:],
            "another enable's row": whole[:4] + [dict(whole[4], enable_id="b" * 32)],
            "the other direction's row": whole[:4] + [dict(whole[4], direction="T-to-S")],
            "another pair's row": whole[:4] + [dict(whole[4], pair_id="c" * 32)],
            "a prune the sender has not seen": [pruned(2), *whole[2:]],
        }
        for name, rows in cases.items():
            with self.subTest(name):
                self.differs(sender, rows)
        with self.subTest("a row the sender does not know"):
            self.differs(sent(1) + sent(3), [inbound(1), inbound(2), inbound(3)])
        for changes in ({"count": 4}, {"receipts_digest": "0" * 64}, {"high": 4}, {"high": 1000, "count": 6},
                        {"frontier": 1, "checkpoint_digest": "f" * 64}):
            with self.subTest(changes=changes):
                self.differs(sender, whole, **changes)

    def test_a_shared_frontier_covers_what_is_below_it(self):
        frontier = dict(SCOPE, kind="remote_reconcile_frontier", id="f", direction=IN, frontier=3, checkpoint_digest="f" * 64)
        sender = [*(row for n in range(1, 6) for row in sent(n)), frontier]
        reply, _ = self.equal(sender, [pruned(3), inbound(4), inbound(5)])
        self.assertEqual(("pruned", 3, "f" * 64), (reply["state"], reply["frontier"], reply["checkpoint_digest"]))
        self.differs(sender, [pruned(3, "e" * 64), inbound(4), inbound(5)])
        self.differs(sender, [pruned(4), inbound(5)])
        # The same digest under another number, with the same rows above both.
        self.differs(sent(5) + [dict(frontier, frontier=4)], [pruned(3), inbound(5)])
        # What is at or below the shared frontier is settled by it, whether or not its row is still here.
        self.equal(sender, [inbound(2), pruned(3), inbound(4), inbound(5)])

    def test_a_retirement_with_an_exception_is_always_left_to_the_pages(self):
        """A receipt at or below the frontier counts there, and the summary does not name one."""
        frontier = dict(SCOPE, kind="remote_reconcile_frontier", id="f", direction=IN, frontier=3, checkpoint_digest="f" * 64)
        sender = [*(row for n in range(1, 6) for row in sent(n)), frontier]
        excepted = dict(pruned(3), exceptions=[[2, witness(2, "e"), None, {"refused": {"code": "cross_node_not_allowed"}}]])
        self.differs(sender, [excepted, inbound(4), inbound(5)])

    def test_a_block_refuses_before_any_comparison(self):
        block = dict(SCOPE, kind="remote_session_refused", id="b", direction=IN, code=HISTORY)
        with self.assertRaises(ProtocolRefusal) as refused:
            self.judge(sent(1), [inbound(1), block])
        self.assertEqual(HISTORY, refused.exception.code)

    def test_only_the_pages_report_lost_history_and_with_the_exact_receipt(self):
        sender = [row for n in range(1, 4) for row in sent(n)]
        side = self.differs(sender, [inbound(1), inbound(3)])
        _, header, pages, identity = offered(sender)
        with self.assertRaises(ProtocolRefusal) as refused:
            side.inventory(dict(header, **pages[0], t="reconcile", phase="inventory", scan_id=identity))
        self.assertEqual(HISTORY, refused.exception.code)
        self.assertEqual({"seq": 2, "receipt_digest": witness(2)}, side.published[0]["evidence"])

    def test_a_session_carries_one_summary_then_one_page_for_a_direction(self):
        sender = sent(1) + sent(2)
        frame, header, pages, identity = offered(sender)
        page = dict(header, **pages[0], t="reconcile", phase="inventory", scan_id=identity)
        side = consumer([inbound(1), inbound(2)], incoming=True)
        side.summary(frame)
        for again in (side.summary, side.inventory):
            if again == side.summary:
                self.assertRaises(ProtocolRefusal, again, frame)
        self.assertEqual("checked", side.inventory(page)["phase"])
        self.assertRaises(ProtocolRefusal, side.inventory, page)
        side = consumer([inbound(1), inbound(2)], incoming=True)
        side.inventory(page)
        self.assertRaises(ProtocolRefusal, side.summary, frame)

    def test_a_malformed_summary_is_refused_and_grants_nothing(self):
        sender = sent(1) + sent(2, receipted=False) + sent(3, receipted=False)
        frame = offered(sender)[0]
        two, three = frame["outstanding"]
        wide = [[n, "0" * 64] for n in range(1, 258)]
        for changes in ({"count": True}, {"count": -1}, {"high": 1.0}, {"high": 2}, {"receipts_digest": "F" * 64},
                        {"outstanding": [three, two]}, {"outstanding": [two, two]}, {"outstanding": [[0, "0" * 64]]},
                        {"outstanding": [[2, "x"]]}, {"outstanding": [2]}, {"outstanding": None}, {"frontier": 1},
                        {"checkpoint_digest": "f" * 64}, {"outstanding": wide, "high": 300}, {"direction": "T-to-S"},
                        {"pair_id": "c" * 32}):
            with self.subTest(changes=str(changes)[:60]):
                side = consumer([inbound(1)], incoming=True)
                self.assertRaises(ProtocolRefusal, side.summary, signed(frame, **changes))
                self.assertEqual((None, []), (side.permit, side.published))
        for broken in (dict(frame, scan_id="0" * 64), dict(frame, extra=1), {k: v for k, v in frame.items() if k != "count"}):
            side = consumer([inbound(1)], incoming=True)
            self.assertRaises(ProtocolRefusal, side.summary, broken)
            self.assertIsNone(side.permit)

    def test_more_than_256_open_sends_refuse_before_any_frame(self):
        rows = [row for n in range(1, 258) for row in sent(n, receipted=False)]
        with self.assertRaises(ProtocolRefusal) as refused:
            offered(rows)
        self.assertEqual("cross_rate_limited", refused.exception.code)

    def test_a_reply_that_claims_another_frontier_is_not_taken_for_equal(self):
        frame, header, pages, identity = offered(sent(1))
        side = consumer(sent(1), incoming=False)
        exchange = session._Exchange(side, None, None, None)
        exchange.header, exchange.pages, exchange.identity = header, pages, identity
        exchange.selected, exchange.summary, exchange.summing = pages[0], session._pick(frame, session._SUMMARY), True
        reply = dict(t="reconcile", phase="checked", pair_id=PAIR, direction=IN, scan_id=frame["scan_id"], state="pruned",
                     frontier=1, checkpoint_digest="f" * 64)
        self.assertRaises(ProtocolRefusal, exchange.handle, reply, None)
        equal = dict(reply, state="current", frontier=0, checkpoint_digest=None)
        self.assertRaises(ProtocolRefusal, exchange.handle, dict(equal, scan_id=identity), None)
        self.assertIsNone(side.permit_out)
        exchange.handle(equal, None)
        self.assertEqual("reconciled", exchange.status.outcome)
        self.assertEqual([], side.published)


def confirmed(number):
    return dict(SCOPE, kind="remote_receipt_confirmed", id=f"c-{number}", direction=IN, delivery_seq=number, inbound_id=f"in-{number}")


class MadeUpTests(TestCase):
    """R12 Am5.15: the peer names the receipts it holds, so a lost `receipt_ack` is made up. Nothing else is."""

    def numbers(self, side):
        self.assertEqual({"remote_receipt_confirmed"}, {row["kind"] for row in side.published} or {"remote_receipt_confirmed"})
        return [row["delivery_seq"] for row in side.published]

    def after_summary(self, sender, receiver):
        side = consumer(receiver, incoming=True)
        reply = side.summary(offered(sender)[0])
        self.assertEqual([], side.published, "the comparison itself wrote a row")
        side.make_up()
        return reply["phase"], side

    def test_an_equal_summary_confirms_every_counted_receipt_that_has_none(self):
        sender = [row for n in range(1, 6) for row in sent(n)]
        rows = [*(inbound(n) for n in range(1, 6)), confirmed(1), confirmed(4)]
        phase, side = self.after_summary(sender, rows)
        self.assertEqual(("checked", [2, 3, 5]), (phase, self.numbers(side)))
        row = side.published[0]
        from floati.cross_reserve import completion_id, delivery_key
        self.assertEqual(dict(SCOPE, direction=IN, delivery_seq=2, envelope_digest=witness(2, "e"), receipt_id="rcpt-2",
                              receipt_digest=witness(2), kind="remote_receipt_confirmed", schema_version=2, inbound_id="in-2",
                              id=completion_id(delivery_key("in-2"), "remote_receipt_confirmed")), row)
        side.make_up()
        self.assertEqual([2, 3, 5], self.numbers(side), "a second look wrote it again")

    def test_nothing_is_confirmed_for_what_is_open_or_newer(self):
        # 2 arrived and its receipt never got back, 4 is newer than what the sender looked at.
        sender = sent(1) + sent(2, receipted=False) + sent(3)
        phase, side = self.after_summary(sender, [inbound(1), inbound(2), inbound(3), inbound(4)])
        self.assertEqual(("checked", [1, 3]), (phase, self.numbers(side)))

    def test_an_unequal_summary_confirms_nothing(self):
        phase, side = self.after_summary(sent(1) + sent(2) + sent(3), [inbound(1), inbound(3)])
        self.assertEqual(("compare", []), (phase, self.numbers(side)))

    def page(self, sender, receiver, number=0):
        side = consumer(receiver, incoming=True)
        _, header, pages, identity = offered(sender)
        frame = dict(header, **pages[number], t="reconcile", phase="inventory", scan_id=identity)
        return side, frame

    def test_a_page_entry_that_matches_confirms_its_own_receipt_even_before_the_last_page(self):
        many = range(1, 301)
        side, frame = self.page([row for n in many for row in sent(n)], [*(inbound(n) for n in many),
                                                                          *(confirmed(n) for n in many if n not in (3, 256, 290))])
        self.assertEqual("continue", side.inventory(frame)["phase"])
        side.published.clear()  # The scan's own progress row.
        side.make_up()
        self.assertEqual([3, 256], self.numbers(side), "290 is on the next page")

    def test_a_page_confirms_nothing_that_is_open_or_already_retired(self):
        sender = sent(1) + sent(2, receipted=False) + sent(3)
        side, frame = self.page(sender, [inbound(1), inbound(2), pruned(1), inbound(3)])
        self.assertEqual("checked", side.inventory(frame)["phase"])
        side.published.clear()
        side.make_up()
        self.assertEqual([3], self.numbers(side))

    def test_lost_history_confirms_nothing_not_even_what_matched(self):
        side, frame = self.page(sent(1) + sent(2) + sent(3), [inbound(1), inbound(3)])
        self.assertRaises(ProtocolRefusal, side.inventory, frame)
        side.published.clear()
        side.make_up()
        self.assertEqual([], self.numbers(side))

    def test_at_most_32_in_a_session_oldest_first_and_4_in_a_hold(self):
        many = range(1, 101)
        rows, done = [inbound(n) for n in many], []
        for expected in (range(1, 33), range(33, 65), range(65, 97), range(97, 101), ()):
            side = consumer([*rows, *done], incoming=True)
            side.summary(offered([row for n in many for row in sent(n)])[0])
            looked = side.views
            side.make_up()
            self.assertEqual(list(expected), self.numbers(side))
            self.assertEqual(-(-len(expected) // 4), side.views - looked)
            done += [dict(row) for row in side.published]

    def test_making_up_takes_about_a_second_and_never_a_long_wait_for_the_lock(self):
        """The peer's next frame may already be here, and its own handling may wait 8 s of the 10 s the peer allows."""
        many = range(1, 33)
        side = consumer([inbound(n) for n in many], incoming=True)
        side.summary(offered([row for n in many for row in sent(n)])[0])
        clock, whole = [100.0], side.journal.ingress_frame

        def slow(opened, verb):
            clock[0] += 0.4
            return whole(opened, verb)

        side.journal.ingress_frame = slow
        with mock.patch.object(session, "monotonic", lambda: clock[0]):
            side.make_up()
        self.assertEqual((12, ["short"]), (len(side.published), side.waits))
        side = consumer([inbound(1), confirmed(1)], incoming=True)
        side.summary(offered(sent(1))[0])
        side.make_up()
        self.assertEqual([], side.waits, "nothing was owed, so nothing may shorten a wait")

    def test_the_answer_goes_out_before_any_confirmation_is_written(self):
        side = consumer([inbound(1), inbound(2)], incoming=True)
        sent_at = []
        side.send = lambda frame, deadline: sent_at.append((frame["phase"], len(side.published)))
        side.dispatch(offered(sent(1) + sent(2))[0], None)
        self.assertEqual([("checked", 0)], sent_at)
        self.assertEqual([1, 2], self.numbers(side))

    def test_each_row_is_looked_up_again_under_its_own_hold(self):
        many = range(1, 7)
        side = consumer([inbound(n) for n in many], incoming=True)
        side.summary(offered([row for n in many for row in sent(n)])[0])
        # Between the answer and the hold: a restore changed 2 and lost 3, and the acknowledgement of 5 came in after all.
        side.records[:] = [inbound(1), dict(inbound(2), receipt_digest="0" * 64), inbound(4), inbound(5), confirmed(5), inbound(6)]
        side.make_up()
        self.assertEqual([1, 4, 6], self.numbers(side))

    def test_a_stop_a_block_or_a_busy_journal_leaves_the_rest_for_later(self):
        many = range(1, 10)
        sender = [row for n in many for row in sent(n)]

        def ready():
            side = consumer([inbound(n) for n in many], incoming=True)
            side.summary(offered(sender)[0])
            return side

        side = ready()
        side.journal.stopping = lambda: len(side.published) >= 4
        side.make_up()
        self.assertEqual([1, 2, 3, 4], self.numbers(side))
        side = ready()
        whole = side.journal.ingress_frame

        def busy(opened, verb):
            if side.published:
                raise ProtocolRefusal("ledger_lock_timeout", "busy")
            return whole(opened, verb)

        side.journal.ingress_frame = busy
        side.make_up()
        self.assertEqual([1, 2, 3, 4], self.numbers(side))
        side = ready()
        side.records.append(dict(SCOPE, kind="remote_session_refused", id="b", direction=IN, code=HISTORY))
        self.assertRaises(ProtocolRefusal, side.make_up)
        self.assertEqual([], self.numbers(side))


class MostPagesTests(TestCase):
    """The bound on a scan comes from the budget and the smallest legal rows, not from a number somebody chose."""

    def test_retry_after_the_scan_limit_starts_over(self):
        from floati import cross_peer

        peer = SimpleNamespace(transport=mock.Mock())
        requests = []

        def exchange(*args, page, scan_id, **options):
            requests.append((page, scan_id))
            if page == 2:
                return session.ReceiptStatus("delivered_remote")
            return session.ReceiptStatus("UNKNOWN", code="cross_reconcile_incomplete",
                                         scan_id="scan", next_page=page + 1)

        def carry():
            return cross_peer.InstalledPeer._carry(peer, None, "r", "sender", deadline=1)

        with mock.patch.object(cross_peer, "send_outbound", exchange):
            with mock.patch.object(cross_peer, "_most_pages", return_value=2):
                stopped = carry()
            self.assertEqual(("UNKNOWN", "cross_reconcile_incomplete"), (stopped.outcome, stopped.code))
            self.assertEqual([(0, None), (1, "scan")], requests)
            requests.clear()
            retried = carry()
            self.assertEqual([(0, None), (1, "scan"), (2, "scan")], requests)
            self.assertEqual("delivered_remote", retried.outcome)

    def test_a_scan_finishes_even_one_number_beyond_the_sixth_page(self):
        from floati import cross_peer

        # The receiver retired everything. Its checked frontier comes back only on the last page.
        for total, lengths in ((256, [256]), (257, [256, 1]), (1536, [256] * 6), (1537, [256] * 6 + [1])):
            rows = [row for n in range(1, total + 1) for row in sent(n)]
            _, header, pages, identity = offered(rows)
            self.assertEqual(lengths, [len(page["receipted"]) for page in pages])
            history, seen = [pruned(total)], []

            def exchange(*args, page, scan_id, **options):
                self.assertEqual(identity if page else None, scan_id)
                side = consumer(history, incoming=True)
                reply = side.inventory(dict(header, **pages[page], t="reconcile", phase="inventory", scan_id=identity))
                history.extend(side.published)
                seen.append(page)
                if reply["phase"] == "continue":
                    return session.ReceiptStatus("UNKNOWN", code="cross_reconcile_incomplete", scan_id=reply["scan_id"],
                                                 next_page=reply["next_page"])
                self.assertEqual(("checked", total), (reply["phase"], reply["frontier"]))
                return session.ReceiptStatus("delivered_remote")

            peer = SimpleNamespace(transport=mock.Mock())
            with mock.patch.object(cross_peer, "send_outbound", exchange):
                result = cross_peer.InstalledPeer._carry(peer, None, "r", "sender", deadline=1)
            self.assertEqual("delivered_remote", result.outcome, (total, result.code, seen))
            self.assertEqual(list(range(len(lengths))), seen)

    def test_a_full_pair_needs_at_most_this_many_pages(self):
        from floati.cross_peer import _most_pages

        from floati.cross_reserve import project

        intent, attempt, receipt = smallest_message()
        settled = project([intent, attempt, receipt])
        size = settled.pair_data[intent["pair_id"]].bytes
        opens = project([intent]).data_bytes
        self.assertEqual((2, 1), (settled.data_slots, settled.connections.slots))
        most = (PAIR_DATA_BUDGET.bytes - 256 * opens) // size + 256
        self.assertEqual(-(-most // 256), _most_pages())
        self.assertTrue(4 <= _most_pages() <= 8, _most_pages())
        self.assertEqual(1, most_messages(Budget(size, 100), 0))
        self.assertEqual(3, most_messages(Budget(10 ** 9, 6), 0))
        self.assertEqual(4, most_messages(Budget(10 ** 9, 6), 2))
        self.assertEqual(2, most_messages(Budget(10 ** 9, 2), 256))
        self.assertEqual(1, most_messages(Budget(opens, 256), 256))
        self.assertEqual(0, most_messages(Budget(opens - 1, 256), 256))

    def test_no_legal_outbound_row_is_smaller(self):
        from floati.cross_delivery import _FIELDS, digest, enc, request_commitment, sender_replay_price

        row = dict(smallest_message()[0])
        placed = {key: row.pop(key) for key in ("seq", "prev")}
        def built(changes, envelope_changes):
            body = dict(row, **changes)
            envelope = dict(row["envelope"], **envelope_changes)
            fields = {key: envelope[key] for key in _FIELDS if key in envelope}
            body.update(envelope=envelope, request_sha256=request_commitment({"verb": body["verb"], "envelope_fields": fields}),
                        envelope_digest=digest(enc(b"floati-remote-envelope-v5"), enc(encode_frame(envelope)[:-1])))
            body["replay_price"] = sender_replay_price(body)
            validate_outbound(body)
            return _data_charge(ControlState(), dict(body, **placed), len(encode_frame(dict(body, **placed)))).bytes

        smallest = built({}, {})  # What the budget is charged, as the journal charges it.
        self.assertEqual(max(len(encode_frame(dict(row, **placed))) + 5, row["replay_price"]), smallest)
        tried = 0
        for shorter in (0, "", None, [], {}, True, "a", 9):
            for key in row:
                for changes in (({key: shorter}, {}), ({}, {key: shorter})):
                    try:
                        self.assertGreaterEqual(built(*changes), smallest, (key, shorter))
                    except (ProtocolRefusal, TypeError, KeyError, ValueError, AttributeError):
                        continue
                    tried += 1
            for key in row["envelope"]:
                try:
                    self.assertGreaterEqual(built({}, {key: shorter}), smallest, (key, shorter))
                except (ProtocolRefusal, TypeError, KeyError, ValueError, AttributeError):
                    continue
                tried += 1
        self.assertGreater(tried, 20, "the validators refused every candidate, so nothing was compared")
        for key in row["envelope"]:
            self.assertRaises((ProtocolRefusal, KeyError, TypeError), lambda: built({}, {key: None, "note2": 0}))
