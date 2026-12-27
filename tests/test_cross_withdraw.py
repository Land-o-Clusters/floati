"""R12 Am5.16: a send that nobody repeats is withdrawn by the person who sent it, and nothing else stops a prune for good.

The installed `cross prune` runs on both sides over cleartext, with a fresh receiver process for each connection. Two streams at
once and a listener's own number ride tests/test_cross_duplex.py's real TLS.
"""
from contextlib import contextmanager
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase, mock

from floati import cross_pair_installed as installed
from floati import cross_reserve, cross_session
from floati.cross_authority import Capability
from floati.cross_reserve import Budget, project
from floati.errors import ProtocolRefusal
from tests import test_cross_duplex as duplex
from tests import test_cross_peer as peers
from tests import test_cross_prune as prunes
from tests import test_cross_summary as summaries


class _Unreachable:
    def open(self, target, *, bootstrap):
        raise OSError("nothing answers")


class WithdrawCase(prunes.CrossPruneTests):
    """The prune harness, without its own tests."""

    def setUp(self):
        super().setUp()
        self.root_folder, self.base = self.folder()
        self.files = iter(range(100))

    def lost_send(self, roots, key, **fields):
        """A send whose connection never came up: it has its number, and no receipt."""
        _, sender, pair = roots
        status = self._peer(sender, ssh_runtime=_Unreachable()).send(
            Capability("L", pair, verb="send"), key, peers._request(pair, note=f"n {key}", **fields),
            deadline=monotonic() + 10, timestamp=peers._STAMP)
        self.assertEqual("UNKNOWN", status.outcome)
        return status.record_id

    def run_prune(self, roots, side, *, withdraw=False, cut=None):
        """`(exit code, evidence)` of one `cross prune`, on "receiver" or "sender"."""
        receiver, sender, pair = roots
        self.archive = self.base / f"{next(self.files)}.jsonl"
        if side == "receiver":
            return self.prune(receiver, pair, self.archive, self.root_folder)
        endpoints = peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        with self._cut(cut):
            result = self.prune(sender, pair, self.archive, self.root_folder, withdraw=withdraw, ssh_runtime=endpoints)
            endpoints.collect()
        return result

    def rows_of(self, backend, kind):
        return [row for row in self._rows(backend) if row["kind"] == kind]

    def result_of(self, roots, number):
        row, = [row for row in self.rows_of(roots[0], "remote_inbound") if row["delivery_seq"] == number]
        return row["receipt_body"]["result"]


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the harness is a test case too."""
    import unittest

    suite = unittest.TestSuite()
    for case in (WithdrawTests, FrameTests, StreamTests, RoomTests):
        own = [name for name in loader.getTestCaseNames(case) if name in vars(case)]
        suite.addTests(case(name) for name in own)
    return suite


WITHDRAWN = {"refused": {"code": "cross_withdrawn"}}


class WithdrawTests(WithdrawCase):
    def test_a_withdrawn_number_lets_both_sides_prune_past_it(self):
        roots, caller = self.pair(sends=1)
        receiver, sender, pair = roots
        self.lost_send(roots, "2")
        self._send(roots, caller, "3", peers._request(pair, note="n 3"))
        _, evidence = self.run_prune(roots, "receiver")
        self.assertEqual((1, 1), (evidence["received"]["retired"], evidence["received"]["missing"]))
        self.assertIn(installed.RECEIVED_MISSING_SINGLE.format(label="peer"), evidence["copy"])

        before = self._rows(sender)
        code, evidence = self.run_prune(roots, "sender")
        self.assertEqual(before, self._rows(sender), "a plain prune gave something up, or sent something")
        named, = evidence["open"]["messages"]
        self.assertEqual((2, "2", "local", "peer", "message"), tuple(named[key] for key in ("number", "key", "from", "to", "kind")))
        listing = [installed.OPEN_SENDS_SINGLE.format(label="peer"),
                   installed.OPEN_SEND.format(time=named["time"], node="peer", key="2")]
        self.assertEqual(listing, evidence["copy"][-3:-1])
        self.assertIn(f" --pair-id {pair} --archive FILE --withdraw While peer's history is full it takes none of these: "
                      "withdraw them, or prune there first.", evidence["copy"][-1])
        self.assertEqual(0, code)

        code, evidence = self.run_prune(roots, "sender", withdraw=True)
        self.assertEqual((0, 1, 0, 0), (code, *(evidence["open"][key] for key in ("withdrawn", "arrived", "still_open"))))
        self.assertEqual(listing, self.said.getvalue().splitlines(), "what was given up was not said first")
        self.assertIn(installed.WITHDRAWN_SINGLE.format(label="peer"), evidence["copy"])
        self.assertEqual(1, evidence["sent"]["retired"], "the same connection brought the first frontier back")
        self.assertEqual(WITHDRAWN, self.result_of(roots, 2))
        self.assertFalse(any("envelope" in row for row in self.rows_of(receiver, "remote_inbound") if row["delivery_seq"] == 2))

        self.assertEqual(2, self.run_prune(roots, "receiver")[1]["received"]["retired"])
        self._send(roots, caller, "4", peers._request(pair, note="n 4"))
        self.assertEqual(2, self.run_prune(roots, "sender")[1]["sent"]["retired"])

    def test_the_same_key_says_so_before_and_after_a_prune_and_delivers_nothing(self):
        roots, caller = self.pair(sends=0)
        receiver, sender, pair = roots
        self.lost_send(roots, "1")
        self.run_prune(roots, "sender", withdraw=True)

        def again():
            status, _ = self._send(roots, caller, "1", peers._request(pair, note="n 1"))
            self.assertEqual(("refused_remote", "cross_withdrawn"), (status.outcome, status.code))
            offline = self._peer(sender, ssh_runtime=_Unreachable()).send(
                caller, "1", peers._request(pair, note="n 1"), deadline=monotonic() + 10, timestamp=peers._STAMP)
            self.assertEqual("cross_withdrawn", offline.code)
            with self.assertRaises(ProtocolRefusal) as refused:
                self._send(roots, caller, "1", peers._request(pair, note="something else"))
            self.assertEqual("cross_record_id_conflict", refused.exception.code)

        again()
        self.run_prune(roots, "receiver")
        self._send(roots, caller, "2", peers._request(pair, note="n 2"))
        self.assertEqual(1, self.run_prune(roots, "sender")[1]["sent"]["retired"])
        again()
        self.assertEqual([2], [row["delivery_seq"] for row in self.rows_of(receiver, "remote_inbound")])

    def test_a_message_that_had_arrived_stays_delivered(self):
        roots = self._roots(allow=("peer",))
        receiver, _, pair = roots
        status, _ = self._send(roots, Capability("L", pair, verb="send"), "1", peers._request(pair, note="n 1"), cut="receipt")
        self.assertEqual("UNKNOWN", status.outcome)
        held = self.rows_of(receiver, "remote_inbound")
        _, evidence = self.run_prune(roots, "sender", withdraw=True)
        self.assertEqual((0, 1, 0), tuple(evidence["open"][key] for key in ("withdrawn", "arrived", "still_open")))
        self.assertIn(installed.WITHDRAW_ARRIVED.format(count=1), evidence["copy"])
        self.assertEqual(held, self.rows_of(receiver, "remote_inbound"))

    def test_a_cut_at_any_frame_leaves_the_number_open_or_settled_and_the_next_run_agrees(self):
        for cut in ("withdraw", "receipt", "receipt_ack"):
            for then in ("withdraw", "send"):
                with self.subTest(cut=cut, then=then):
                    roots, caller = self.pair(sends=0)
                    receiver, sender, pair = roots
                    self.lost_send(roots, "1")
                    code, evidence = self.run_prune(roots, "sender", withdraw=True, cut=cut)
                    wrote = [row["receipt_body"]["result"] for row in self.rows_of(receiver, "remote_inbound")]
                    self.assertEqual([] if cut == "withdraw" else [WITHDRAWN], wrote)
                    knows = cut == "receipt_ack"
                    self.assertEqual((0 if knows else 35, 0 if knows else 1), (code, evidence["open"]["still_open"]))
                    self.assertFalse(any("nothing was withdrawn" in line for line in evidence["copy"]), "it cannot know that")
                    if then == "withdraw":
                        self.run_prune(roots, "sender", withdraw=True)
                        last = WITHDRAWN
                    else:
                        self._send(roots, caller, "1", peers._request(pair, note="n 1"))
                        last = WITHDRAWN if wrote else {"refused": {"code": "cross_node_not_allowed"}}
                    self.assertEqual(last, self.result_of(roots, 1), "two decisions for one number")
                    receipt, = self.rows_of(sender, "remote_peer_receipt")
                    self.assertEqual(last, receipt["receipt_body"]["result"])
                    self._send(roots, caller, "2", peers._request(pair, note="n 2"))  # A lost acknowledgement is made up.
                    self.assertEqual(2, self.run_prune(roots, "receiver")[1]["received"]["retired"])

    def test_without_a_connection_nothing_changes_and_it_says_so(self):
        roots, _ = self.pair(sends=0)
        _, sender, pair = roots
        for key in ("1", "2"):
            self.lost_send(roots, key)
        code, evidence = self.prune(sender, pair, self.base / "none.jsonl", self.root_folder, withdraw=True,
                                    ssh_runtime=_Unreachable())
        self.assertEqual((35, 0, 2), (code, evidence["open"]["withdrawn"], evidence["open"]["still_open"]))
        self.assertEqual([installed.WITHDRAW_UNREACHED.format(label="peer"), installed.WITHDRAW_LEFT.format(count=2)],
                         evidence["copy"][-3:-1])
        self.assertTrue(evidence["copy"][-1].startswith("If peer will not come back, end the pair: floati cross unpair --root "))
        self.assertTrue(evidence["copy"][-1].endswith(f" --pair-id {pair}"))

    def test_stopped_between_two_numbers_leaves_only_whole_results(self):
        roots, _ = self.pair(sends=0)
        receiver, sender, pair = roots
        for key in ("1", "2", "3"):
            self.lost_send(roots, key)
        endpoints = peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        peer = self._peer(sender, ssh_runtime=endpoints)
        rows, _ = installed._open_sends(self._rows(sender), pair, "T-to-S")
        real, seen = peer.withdraw, []

        def interrupted(*arguments, **options):
            if len(seen) == 2:
                raise KeyboardInterrupt
            seen.append(real(*arguments, **options).code)
            return peer.receipt(arguments[1])

        with mock.patch.object(peer, "withdraw", interrupted), self.assertRaises(KeyboardInterrupt):
            installed._withdraw(peer, self.root_folder, pair, rows, no_route=False)
        endpoints.collect()
        self.assertEqual(["cross_withdrawn"] * 2, seen)
        self.assertEqual([1, 2], [row["delivery_seq"] for row in self.rows_of(receiver, "remote_inbound")])
        self.assertEqual(["3"], [row["idempotency_key"] for row in installed._open_sends(self._rows(sender), pair, "T-to-S")[0]])

    def test_the_message_of_a_node_that_no_longer_sends_can_be_withdrawn(self):
        roots, _ = self.pair(sends=0)
        receiver, sender, pair = roots
        record = self.lost_send(roots, "1")
        endpoints = peers._ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        peer = self._peer(sender, ssh_runtime=endpoints)
        peer._senders = lambda: {"another"}  # "local" was retired here.
        with self.assertRaises(ProtocolRefusal):
            peer.send(Capability("L", pair, verb="send"), "1", peers._request(pair, note="n 1"), deadline=monotonic() + 10)
        self.assertEqual("cross_withdrawn", peer.withdraw(pair, record, "local", deadline=monotonic() + 10).code)
        endpoints.collect()

    def test_a_busy_receiver_makes_it_wait_and_not_fail(self):
        roots, _ = self.pair(sends=0)
        _, sender, pair = roots
        rows = [{"id": f"r{n}", "envelope": {"sender_node": "local"}} for n in range(2)]
        said = [("transient_refused", "cross_rate_limited"), ("transient_refused", "cross_rate_limited"),
                ("refused_remote", "cross_withdrawn"), ("delivered_remote", None)]
        paused, peer = [], self._peer(sender)
        with mock.patch.object(peer, "withdraw", lambda *_, **__: cross_session.ReceiptStatus(said[0][0], code=said.pop(0)[1])):
            result = installed._withdraw(peer, self.root_folder, pair, rows, no_route=False, pause=paused.append)
        self.assertEqual((({"withdrawn": 1, "arrived": 1}, None), [2.0, 2.0]), (result, paused))

    def test_each_answer_is_counted_for_what_it_was_and_a_used_number_stops_nothing(self):
        roots, _ = self.pair(sends=0)
        _, sender, pair = roots
        for key in "12345":
            self.lost_send(roots, key)
        answers = [("transient_refused", "remote_envelope_conflict"), ("refused_remote", "cross_node_not_allowed"),
                   ("delivered_remote", None), ("refused_remote", "cross_withdrawn"), ("transient_refused", "remote_envelope_conflict")]
        peer = self._peer(sender)
        with mock.patch.object(peer, "withdraw", lambda *_, **__: cross_session.ReceiptStatus(answers[0][0], code=answers.pop(0)[1])):
            lines, evidence, complete = installed._settle_open(peer, self.root_folder, pair, "T-to-S", "peer", withdraw=True,
                                                               no_route=False)
        self.assertEqual([1, 1, 1, 2, 0], [evidence[key] for key in ("withdrawn", "arrived", "refused", "used", "still_open")])
        self.assertFalse(complete)
        self.assertEqual([installed.WITHDRAWN_SINGLE.format(label="peer"), installed.WITHDRAW_ARRIVED.format(count=1),
                          "1 had been refused there already.", installed.WITHDRAW_USED.format(count=2, label="peer")], lines)

    def test_a_restored_senders_used_number_is_said_and_the_next_one_is_still_withdrawn(self):
        """The independent review's P2, by its own steps."""
        roots, caller = self.pair(sends=1)
        receiver, sender, pair = roots
        files = lambda: {path: path.read_bytes() for path in Path(sender.directory).iterdir() if path.name.startswith("journal")}
        backup = files()
        self._send(roots, caller, "old", peers._request(pair, note="old"))
        for path in files():
            path.unlink()
        for path, data in backup.items():
            path.write_bytes(data)
        status, _ = self._send(roots, caller, "new", peers._request(pair, note="new"))
        self.assertEqual("remote_envelope_conflict", status.code)
        self.lost_send(roots, "later")
        code, evidence = self.run_prune(roots, "sender", withdraw=True)
        self.assertEqual((35, 1, 1, 0), (code, *(evidence["open"][key] for key in ("used", "withdrawn", "still_open"))))
        self.assertIn(installed.WITHDRAW_USED_SINGLE.format(label="peer"), evidence["copy"])

    def test_a_receiver_that_never_stops_saying_later_is_left_after_a_minute(self):
        roots, _ = self.pair(sends=0)
        _, sender, pair = roots
        rows = [{"id": f"r{n}", "envelope": {"sender_node": "local"}} for n in range(200)]
        now, peer, calls = [0.0], self._peer(sender), [0]

        def answers(settled):
            def withdraw(*_, **__):
                calls[0] += 1
                if calls[0] % 10 and calls[0] <= settled:
                    return cross_session.ReceiptStatus("refused_remote", code="cross_withdrawn")
                return cross_session.ReceiptStatus("transient_refused", code="cross_rate_limited")
            return withdraw

        def pause(seconds):
            now[0] += seconds
            self.assertLess(now[0], 1000, "it waits for ever")

        for settled, withdrawn, least in ((0, 0, 60), (100, 90, 78)):  # Ten waits on the way, and then its minute.
            with self.subTest(settled=settled), mock.patch.object(peer, "withdraw", answers(settled)):
                now[0], calls[0] = 0.0, 0
                result = installed._withdraw(peer, self.root_folder, pair, rows, no_route=False, clock=lambda: now[0], pause=pause)
                self.assertEqual(({"withdrawn": withdrawn} if withdrawn else {}, "cross_rate_limited"), (result[0], result[1].code))
                self.assertTrue(least <= now[0] <= least + 4, now[0])

    def test_an_answer_that_a_restore_left_open_names_the_only_way_out(self):
        pair, question = "p" * 32, {"kind": "remote_inbound", "delivery_seq": 1, "envelope_id": "renv-q", "id": "q"}
        answer = {"kind": "remote_outbound", "schema_version": 2, "id": "a", "delivery_seq": 3, "envelope_id": "renv-a",
                  "envelope": {"kind": "ask_answer", "reply_to": "renv-q"}}
        question.update(pair_id=pair, direction="S-to-T")
        answer.update(pair_id=pair, direction="T-to-S")
        for frontier, said, field in ((2, installed.RECEIVED_ANSWER, "open_answers"), (3, installed.RECEIVED_ANSWER_LOST, "lost_answers")):
            with self.subTest(frontier=frontier):
                rows = [question, answer, {"kind": "remote_reconcile_frontier", "id": "f", "pair_id": pair, "direction": "T-to-S",
                                           "frontier": frontier}]
                journal = SimpleNamespace(read_committed=lambda **_: SimpleNamespace(records=rows))
                lines, evidence = installed._held_back(journal, pair, "S-to-T", "T-to-S", "peer", 0)
                self.assertEqual(([said.format(label="peer")], {field: True}), (lines, evidence))

    def test_a_restored_sender_is_told_what_can_never_be_settled(self):
        roots, caller = self.pair(sends=2)
        receiver, sender, pair = roots
        self.run_prune(roots, "receiver")
        self._send(roots, caller, "3", peers._request(pair, note="n 3"))
        rows = [row for row in self._rows(sender) if not (row["kind"] == "remote_peer_receipt" and row["wire_seq"] == 2)]
        waiting, lost = installed._open_sends(rows, pair, "T-to-S")
        self.assertEqual(([], [2]), (waiting, [row["delivery_seq"] for row in lost]))
        peer = SimpleNamespace(journal=SimpleNamespace(read_committed=lambda **_: SimpleNamespace(records=rows)))
        lines, evidence, _ = installed._settle_open(peer, self.root_folder, pair, "T-to-S", "peer", withdraw=True,
                                                    no_route=False)
        self.assertEqual(([installed.OPEN_LOST_SINGLE.format(label="peer")], [2]),
                         (lines, [item["number"] for item in evidence["lost"]]))

    def test_the_first_message_past_the_limit_is_refused_before_it_is_written(self):
        """Today it takes a number, and from then on no summary can name them all: nothing gets through again."""
        from floati import cross_journal

        with mock.patch.object(cross_session, "_PAGE_SIZE", 3), mock.patch.object(cross_journal, "OPEN_SENDS", 3):
            roots, caller = self.pair(sends=0)
            receiver, sender, pair = roots
            for key in "123":
                self.lost_send(roots, key)
            before = self._rows(sender)
            with self.assertRaises(ProtocolRefusal) as refused:
                self.lost_send(roots, "4")
            self.assertEqual("cross_open_sends_full", refused.exception.code)
            self.assertEqual(before, self._rows(sender))
            status, _ = self._send(roots, caller, "1", peers._request(pair, note="n 1"))
            self.assertEqual("refused_remote", status.outcome, "a repeat of an old one no longer arrives")
            self.assertEqual(2, self.run_prune(roots, "sender", withdraw=True)[1]["open"]["withdrawn"])
            self.assertEqual("refused_remote", self._send(roots, caller, "4", peers._request(pair, note="n 4"))[0].outcome)
        self.assertEqual(256, cross_reserve.OPEN_SENDS)


class FrameTests(TestCase):
    """The receiver's judgement of one `withdraw` frame, below the wire."""

    def side(self, *rows, permit=True):
        side = summaries.consumer([dict(summaries.SCOPE, kind="cross_optin", id="x"), *rows], incoming=True)
        side.permit = ("journal", len(side.records), cross_session.digest(cross_session.encode_frame(side.records[-1]))) if permit else None
        return side

    def frame(self, number, **changes):
        return dict({"t": "withdraw", "pair_id": summaries.PAIR, "direction": summaries.IN, "seq": number,
                     "envelope_digest": summaries.witness(number, "e")}, **changes)

    def test_only_an_exact_frame_under_a_permit_closes_a_number(self):
        for name, side, frame in (
                ("no permit", self.side(permit=False), self.frame(1)),
                ("the other direction", self.side(), self.frame(1, direction="T-to-S")),
                ("another pair", self.side(), self.frame(1, pair_id="0" * 32)),
                ("no number", self.side(), self.frame(0)),
                ("no digest", self.side(), self.frame(1, envelope_digest="x")),
                ("more than a number", self.side(), self.frame(1, envelope={}))):
            with self.subTest(name):
                self.assertRaises(ProtocolRefusal, side.withdraw, frame)
                self.assertEqual([], side.published)
        side = self.side()
        answer = side.withdraw(self.frame(1))
        self.assertEqual(("receipt", WITHDRAWN), (answer["t"], answer["body"]["result"]))
        row, = side.published
        self.assertNotIn("envelope", row)

    def test_the_listeners_own_channel_takes_a_withdrawal_and_nothing_new_beside_it(self):
        from floati.cross_channel import _request

        asked = {"v": 1, "verb": "withdraw", "pair_id": summaries.PAIR, "record_id": "r", "sender": "s", "wait_ms": 1}
        self.assertEqual(asked, _request(asked))
        self.assertIsNone(_request(dict(asked, verb="prune")))

    def test_what_is_here_wins_and_another_digest_changes_nothing(self):
        held = summaries.inbound(1, receipt_body={"result": {"accepted": {"record_id": "rmsg"}}})
        side = self.side(held)
        self.assertEqual(held["receipt_body"], side.withdraw(self.frame(1))["body"])
        self.assertEqual("remote_envelope_conflict", side.withdraw(self.frame(1, envelope_digest="0" * 64))["code"])
        self.assertEqual("remote_below_frontier", self.side(summaries.pruned(4)).withdraw(self.frame(3))["code"])
        self.assertEqual([], side.published)

    def test_a_withdrawal_counts_against_the_same_rate_and_the_same_gap(self):
        side = self.side()
        answers = [side.withdraw(self.frame(number)).get("code") for number in range(1, 13)]
        self.assertEqual([None] * 10 + ["cross_rate_limited"] * 2, answers)
        self.assertEqual("cross_rate_limited", self.side().withdraw(self.frame(1026))["code"])


class StreamTests(duplex.DuplexSessionTests):
    def test_two_full_senders_can_withdraw_their_first_numbers_on_one_stream(self):
        # Each side can just allocate one intent (one slot plus 64 + 5). Neither has a prefix to prune.
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(3670016, 70)):
            run = self.pair_up()
            first, = self.rows(run.client, "remote_outbound")
            other = self.reverse(run)
            for peer in (run.client, run.server):
                self.assertEqual([], self.rows(peer, "remote_inbound"))
                self.assertEqual(1, project(peer.journal.read_committed().records).pair_data[duplex.lan._PAIR].slots)
            answer = self.submit(run, other, verb="withdraw")
            forward = self.withdraw(run.client, first["id"])
            self.assertEqual(("cross_withdrawn", "cross_withdrawn"), (forward.code, answer.result(timeout=20).code))
            self.assertEqual("closed", run.owning.result(timeout=20).outcome)
            for peer, direction in ((run.client, run.server_pair.outbound), (run.server, run.client_pair.outbound)):
                self.assertEqual(1, peer.journal.receiver_reach(duplex.lan._PAIR, direction))
                self.assertEqual(0, cross_reserve.open_numbers(project(peer.journal.read_committed().records)))

    def withdraw(self, peer, record, sender="sender", **options):
        return peer.withdraw(duplex.lan._PAIR, record, sender, deadline=monotonic() + 15, **options)

    def test_a_message_and_its_withdrawal_on_two_streams_get_one_answer(self):
        import threading

        for first in ("envelope", "withdraw"):
            with self.subTest(first=first):
                self.doCleanups() if first == "withdraw" else None
                self.setUp() if first == "withdraw" else None
                run = self.pair_up(sessions=6)
                record = run.client.journal.allocate_outbound(
                    Capability("L", duplex.lan._PAIR, verb="send"), "both", duplex._request(run.client_pair.outbound, note="both"),
                    peers._STAMP).record_id
                real, order = cross_session._Consumer._decide, threading.Event()

                def decide(consumer, sequence, wire_digest, judge):
                    withdraws = judge(None, None) == ("cross_withdrawn", None) if judge.__code__.co_argcount == 0 else False
                    if withdraws == (first == "withdraw"):
                        answer = real(consumer, sequence, wire_digest, judge)
                        order.set()
                        return answer
                    order.wait(10)
                    return real(consumer, sequence, wire_digest, judge)

                def until_told(act, *arguments):
                    """Two dials of one machine at once can overtake each other at the gate. The line of sends prevents that."""
                    for _ in range(3):
                        status = act(*arguments)
                        if status.outcome != "UNKNOWN":
                            break
                    return status

                with mock.patch.object(cross_session._Consumer, "_decide", decide):
                    sent = run.pool.submit(until_told, self.dial_as, run, "both")
                    closed = run.pool.submit(until_told, self.withdraw, run.client, record)
                    results = {sent.result(timeout=30), closed.result(timeout=30)}
                self.assertEqual(1, len({(one.outcome, one.code) for one in results}), results)
                self.assertEqual("delivered_remote" if first == "envelope" else "refused_remote", results.pop().outcome)
                self.assertEqual(1, len(self.rows(run.server, "remote_inbound", run.client_pair.outbound)))
                self.assertEqual(1, len(self.rows(run.client, "remote_peer_receipt", run.client_pair.outbound)))

    def test_a_machine_that_only_answers_withdraws_on_the_other_ones_stream(self):
        run = self.pair_up()
        asking = self.connected(run, hold=5)
        record = self.reverse(run, key="gone", note="gone")
        status = run.owners.submit(Capability("L", duplex.lan._PAIR, verb="withdraw"), record, "sender", deadline=monotonic() + 5)
        asking.result(timeout=15)
        self.assertEqual(("refused_remote", "cross_withdrawn"), (status.outcome, status.code))
        self.assertEqual([], [row for row in self.rows(run.client, "remote_inbound", run.server_pair.outbound) if "envelope" in row])

    def test_an_answer_that_is_still_open_keeps_its_question_and_a_withdrawn_one_lets_it_go(self):
        """No order of prunes loses the question that an answer needs: the one who answers keeps it until that is settled."""
        run = self.pair_up(sessions=2)
        self.dial(run)
        asking, until = run.pool.submit(self.ask, run, monotonic() + 5), monotonic() + 10
        while len(self.rows(run.server, "remote_receipt_confirmed", run.client_pair.outbound)) < 2:
            self.assertLess(monotonic(), until)
        journal, (first, question) = run.server.journal, self.rows(run.server, "remote_inbound", run.client_pair.outbound)
        capability = Capability("L", duplex.lan._PAIR, verb="prune")
        answer = self.reverse(run, key="late", kind="ask_answer", reply_to=question["envelope_id"])
        reach = lambda: journal.receiver_reach(duplex.lan._PAIR, run.client_pair.outbound, finished={first["id"], question["id"]})
        self.assertEqual({question["envelope_id"]}, journal.open_answers(journal.read_committed().records, duplex.lan._PAIR))
        self.assertEqual(1, reach())
        status = run.owners.submit(Capability("L", duplex.lan._PAIR, verb="withdraw"), answer, "sender", deadline=monotonic() + 5)
        self.assertEqual("cross_withdrawn", status.code)
        self.assertEqual(2, reach())
        asking.result(timeout=15)
        self.assertEqual("unchanged", journal.prune_receiver(capability, run.client_pair.outbound, 9)["state"], "nobody read it")
        rows = [row for row in journal.read_committed().records if row["id"] != question["id"]]
        request = duplex._request(run.server_pair.outbound, kind="ask_answer", reply_to=question["envelope_id"], note="too late")
        with mock.patch.object(journal, "_verified", lambda *_, **__: (rows, None)), self.assertRaises(ProtocolRefusal) as refused:
            journal.allocate_outbound(Capability("L", duplex.lan._PAIR, verb="send"), "too-late", request, peers._STAMP)
        self.assertEqual("cross_reply_question_unknown", refused.exception.code)


class RoomTests(WithdrawCase):
    def test_even_the_widest_refusal_and_its_confirmation_fit_one_gap(self):
        from floati.cross_coordinates import MAX_INTEGER, envelope_id, inbound_id
        from floati.cross_delivery import _DURABLE_CODES, sender_receipt
        from floati.framing import encode_frame

        roots, _ = self.pair(sends=1)
        sample, = self.rows_of(roots[0], "remote_inbound")
        for code in _DURABLE_CODES:
            number = MAX_INTEGER - 1
            pair, direction = sample["pair_id"], sample["direction"]
            row = dict(sample, seq=MAX_INTEGER, enable_generation=MAX_INTEGER, delivery_seq=number,
                       id=inbound_id(sample["enable_id"], pair, direction, number),
                       envelope_id=envelope_id(pair, direction, number), ingress_budget=[MAX_INTEGER, 18000])
            body, witness = sender_receipt(row, {"refused": {"code": code}})
            row.update(receipt_body=body, receipt_id=body["receipt_id"], receipt_digest=witness)
            state = cross_reserve.ControlState(received={(pair, direction): (MAX_INTEGER, 1, number - 1)})
            size = len(encode_frame(row))
            self.assertEqual("data", cross_reserve.admit(state, row, size, data=Budget(4096, 5)))
            after = cross_reserve.apply(state, row, size)
            held = cross_reserve.completion_hold(after)[1]
            self.assertEqual((0, 2048, 1), (cross_reserve.open_numbers(after), held.bytes, held.slots))
            self.assertLessEqual(after.data_bytes + held.bytes, 4096)
            self.assertLessEqual(after.data_slots + held.slots, 5)

    def test_a_new_refusal_cannot_take_the_space_for_a_missing_number(self):
        roots, caller = self.pair(sends=0)
        receiver, sender, pair = roots
        first = self.lost_send(roots, "1")
        self.assertEqual("refused_remote", self._send(roots, caller, "2", peers._request(pair))[0].outcome)
        state = project(self._rows(receiver))
        used = state.pair_data[pair]
        self.assertEqual(1, cross_reserve.open_numbers(state, pair))
        limit = Budget(used.bytes + 68 * 1024, used.slots + 69)

        def receive():
            cross_reserve.PAIR_DATA_BUDGET = limit  # Only in the forked receiver.
            return self._peer(receiver)

        endpoints = peers._ForkedEndpoints(receive)
        remote = self._peer(sender, ssh_runtime=endpoints)
        try:
            third = remote.send(caller, "3", peers._request(pair), deadline=monotonic() + 10, timestamp=peers._STAMP)
            self.assertEqual("cross_storage_cap", third.code)
            self.assertEqual([2], [row["delivery_seq"] for row in self.rows_of(receiver, "remote_inbound")])
            gap = remote.withdraw(pair, first, "local", deadline=monotonic() + 10)
            self.assertEqual("cross_withdrawn", gap.code)
            self.assertEqual(WITHDRAWN, self.result_of(roots, 1))
            self.assertEqual(2, self.run_prune(roots, "receiver")[1]["received"]["retired"])
            self.assertEqual("cross_withdrawn", remote.withdraw(pair, third.record_id, "local", deadline=monotonic() + 10).code)
            self.assertEqual(WITHDRAWN, self.result_of(roots, 3))
        finally:
            endpoints.collect()

    def test_only_the_next_withdrawal_can_spend_margin_and_it_leaves_the_frontier(self):
        def refused(pair, number, code="cross_withdrawn"):
            return dict(kind="remote_inbound", pair_id=pair, direction="S-to-T", id=f"{pair}{number}",
                        delivery_seq=number, receipt_body={"result": {"refused": {"code": code}}})

        state = cross_reserve.ControlState()
        for pair, high in (("p", 2), ("q", 3)):
            cross_reserve._apply(state, refused(pair, high), 1000)
            cross_reserve._apply(state, dict(kind="remote_outbound", pair_id=pair, direction="T-to-S",
                                            delivery_seq=1, seq=1, schema_version=2, replay_retained=False,
                                            replay_price=900), 1000)
        self.assertEqual([2, 3, 5], [cross_reserve.open_numbers(state, p) for p in ("p", "q", None)])
        # For each binding resource, compare the exact boundary and one unit below it.
        for limit, used, count in (("pair", state.pair_data["p"], 2), ("root", Budget(state.data_bytes, state.data_slots), 5)):
            for row, margin, opens in ((refused("p", 3), 1, count),
                                       (refused("p", 5), 16, count + 2),
                                       (refused("p", 3, "cross_node_not_allowed"), 16, count)):
                need = Budget(used.bytes + 3048 + (opens + margin) * 4096,
                              used.slots + 2 + opens * 5 + (5 if margin == 1 else 64))
                for short_bytes, short_slots in ((0, 0), (1, 0), (0, 1)):
                    bound = Budget(need.bytes - short_bytes, need.slots - short_slots)
                    pair_cap = bound if limit == "pair" else cross_reserve.PAIR_DATA_BUDGET
                    root_cap = bound if limit == "root" else cross_reserve.DATA_BUDGET
                    with self.subTest(limit=limit, row=row, bound=bound), mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", pair_cap):
                        if not short_bytes and not short_slots:
                            self.assertEqual("data", cross_reserve.admit(state, row, 1000, data=root_cap))
                        else:
                            with self.assertRaises(ProtocolRefusal) as full:
                                cross_reserve.admit(state, row, 1000, data=root_cap)
                            self.assertEqual(("cross_storage_cap", limit), (full.exception.code, full.exception.limit))

    def test_trailing_withdrawals_stop_at_the_guard_then_resume_after_a_prune(self):
        roots, _ = self.pair(sends=1)
        receiver, sender, pair = roots
        lost = [self.lost_send(roots, str(n)) for n in range(2, 6)]
        used = project(self._rows(receiver)).pair_data[pair]

        def receive():
            cross_reserve.PAIR_DATA_BUDGET = Budget(3670016, used.slots + 6 + 5)
            return self._peer(receiver)

        endpoints = peers._ForkedEndpoints(receive)
        remote = self._peer(sender, ssh_runtime=endpoints)
        try:
            def close(record):
                return remote.withdraw(pair, record, "local", deadline=monotonic() + 10).code

            self.assertEqual("cross_storage_cap", close(lost[-1]), "a skip needs room for the new gaps")
            self.assertEqual(["cross_withdrawn"] * 3, [close(record) for record in lost[:3]])
            self.assertEqual("cross_storage_cap", close(lost[-1]))
            self.assertEqual([1, 2, 3, 4], [r["delivery_seq"] for r in self.rows_of(receiver, "remote_inbound")])
            self.assertEqual(4, self.run_prune(roots, "receiver")[1]["received"]["retired"])
            self.assertEqual("cross_withdrawn", close(lost[-1]))
            self.assertEqual(WITHDRAWN, self.result_of(roots, 5))
        finally:
            endpoints.collect()

    @contextmanager
    def nearly_full(self, roots, free):
        """Both sides hold what they hold now, and `free` bytes more."""
        used = max(project(self._rows(side)).pair_data[roots[2]].bytes for side in roots[:2])
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(used + free, 5625)):
            yield

    def test_a_pair_that_is_full_on_both_sides_with_its_oldest_number_open_can_still_be_freed(self):
        roots, caller = self.pair(sends=0)
        _, _, pair = roots
        self.lost_send(roots, "1")
        for key in ("2", "3", "4"):
            self._send(roots, caller, key, peers._request(pair, note="n " * 400))
        with self.nearly_full(roots, 60 * 1024):  # Less than a new message must leave, and all that settling needs.
            with self.assertRaises(ProtocolRefusal) as refused:
                self._send(roots, caller, "5", peers._request(pair, note="n 5"))
            self.assertEqual("cross_storage_cap", refused.exception.code)
            self.assertEqual(0, self.run_prune(roots, "receiver")[1]["received"]["retired"])
            self.assertEqual(1, self.run_prune(roots, "sender", withdraw=True)[1]["open"]["withdrawn"])
            self.assertEqual(4, self.run_prune(roots, "receiver")[1]["received"]["retired"])
            self._send(roots, caller, "4", peers._request(pair, note="n " * 400))  # An old one again carries that back.
            self.assertEqual(4, self.run_prune(roots, "sender")[1]["sent"]["retired"])

    def test_a_new_message_leaves_64_kib_and_4_kib_for_each_open_number(self):
        from floati.cross_reserve import ControlState, admit

        def row(kind, number, **fields):
            return dict({"kind": kind, "pair_id": "p", "direction": "S-to-T", "delivery_seq": number}, **fields)

        def inbound(number, result):
            return row("remote_inbound", number, id=f"i{number}", receipt_body={"result": {result: {}}})

        for name, record, history, charge, opens in (
                ("a send", row("remote_outbound", 3, schema_version=2, replay_retained=False, replay_price=900, id="o", seq=1),
                 [row("remote_outbound", 2, schema_version=2, replay_retained=False, replay_price=900, id="o2", seq=1)], 1005, 2),
                ("a message received after two gaps", inbound(4, "accepted"), [inbound(1, "refused")], 1000 + 3 * 2048, 2),
                ("a refusal above two gaps", inbound(4, "refused"), [inbound(1, "refused")], 1000 + 2048, 2),
                ("a refusal in a gap", inbound(1, "refused"), [inbound(2, "refused")], 1000 + 2048, None)):
            with self.subTest(name):
                state = ControlState()
                for old in history:
                    cross_reserve._apply(state, old, 1000)
                used = state.pair_data["p"].bytes
                need = used + charge + (0 if opens is None else 64 * 1024 + opens * 4096)
                for budget, fits in ((need, True), (need - 1, False)):
                    with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(budget, 5625)):
                        if fits:
                            self.assertEqual("data", admit(state, record, 1000))
                        else:
                            self.assertRaises(ProtocolRefusal, admit, state, record, 1000)
