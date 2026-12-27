"""Reading the inbox must not use up a pair (R6.5, approved 2026-12-22).

A message is released once, when it is first shown: one read, one row for each pair. A plain read of what was
shown before writes nothing. Only `--show-again` makes new tokens. Rows and bytes are counted, never time.
The journal is a fixture with made-up deliveries; the delivery path itself is tests/test_cross_inbox.py's.
"""
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, mock
import hashlib
import io
import json

from floati import cross_inbox as inbox
from floati import cross_reserve
from floati.cross_authority import Capability
from floati.cross_coordinates import envelope_id, inbound_id, showing_tag
from floati.cross_journal import SHOWINGS, AppendResult
from floati.cross_reserve import dead_showings, shown
from floati.errors import ProtocolRefusal
from floati.framing import encode_frame
from floati.inbound_hold import envelope_digest
from tests.test_cross_journal import ENABLE_ONE, CrossJournal, _activation, _opened, _optin, _write


P, Q = "b" * 32, "c" * 32
SHOWN = "remote_presented"


class _Crash(BaseException):
    """The process ends here."""


class ShowingCase(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name).resolve() / "fleet" / "cross"
        self.directory.parent.mkdir()
        self.root = SimpleNamespace(path=self.directory.parent)
        self.journal = CrossJournal(self.directory)
        self.journal.create(ENABLE_ONE)
        _write(self.journal, "A", _optin("enable_complete", None))
        for name, pair in (("c1", P), ("c2", Q)):
            _write(self.journal, "A", _opened(name))
            _write(self.journal, "A", _activation(pair, name))
        patched = mock.patch("floati.inbound_hold.withhold_unapproved", lambda root, node, messages: list(messages))
        patched.start()
        self.addCleanup(patched.stop)
        self.minted = 0

    def deliver(self, count, *, pair=P, start=1, note="made up", node="peer"):
        for number in range(start, start + count):
            local = f"rmsg-0190f0e1a2b37c4d8e9f0a{'1' if pair == P else '2'}{number:09x}"
            row = {"schema_version": 1, "kind": "remote_inbound", "id": inbound_id(ENABLE_ONE, pair, "S-to-T", number),
                   "enable_id": ENABLE_ONE, "enable_generation": 1, "pair_id": pair, "direction": "S-to-T",
                   "delivery_seq": number, "envelope_id": envelope_id(pair, "S-to-T", number), "recipient": node,
                   "local_message_id": local, "envelope_digest": hashlib.sha256(local.encode()).hexdigest(),
                   "received_at": f"2026-12-22T00:{number // 60 % 60:02d}:{number % 60:02d}.000Z",
                   "peer_label_at_commit": "desk" if pair == P else "lamp",
                   "envelope": {"kind": "message", "sender_node": "builder", "message_class": "note", "repo": "r",
                                "sha": "a" * 40, "doc": "d", "note": f"{note} {number}"},
                   "receipt_id": "rcpt-" + "c" * 32, "receipt_digest": "d" * 64,
                   "receipt_body": {"result": {"accepted": {"record_id": local}}}}
            row["hold_digest"] = envelope_digest(inbox.projection(row, self.directory.parent.name))
            self.assertEqual("committed", _write(self.journal, "I", row).status)

    def mint(self):
        self.minted += 1
        return self.minted.to_bytes(32, "big")

    def read(self, session="sess-a", *, journal=None, **options):
        return inbox.show(journal or self.journal, "peer", session, root=self.root, mint=self.mint, **options)

    def rows(self, kind=SHOWN):
        return [row for row in self.journal.read_committed().records if row["kind"] == kind]

    def ack(self, line, *, session="sess-a", message=None):
        return inbox.ack(self.journal, "peer", session, message or line["id"], bytes.fromhex(line["token"]))

    def refused(self, call):
        with self.assertRaises(ProtocolRefusal) as caught:
            call()
        return caught.exception.code

    @staticmethod
    def states(messages):
        return dict(Counter(message["showing"]["state"] for message in messages))


class OneRowTests(ShowingCase):
    def test_one_read_is_one_row_whatever_the_number_of_messages(self):
        done = 0
        for count in (1, 7, 50):
            with self.subTest(messages=count):
                before = len(self.journal.read_committed().records)
                self.deliver(count, start=done + 1)
                done += count
                messages, trailer, waiting = self.read()
                self.assertEqual(count, len(trailer))
                self.assertEqual(done, len(messages))
                self.assertEqual(before + count + 1, len(self.journal.read_committed().records))
                self.assertEqual((done, 0), (waiting["total"], waiting["not_listed"]))
        self.assertEqual([1, 7, 50], [len(row["items"]) for row in self.rows()])

    def test_two_pairs_are_two_rows_and_every_message_comes_before_the_first_token(self):
        self.deliver(2)
        self.deliver(3, pair=Q)
        messages, trailer, _ = self.read()
        self.assertEqual([(P, 2), (Q, 3)], sorted((row["pair_id"], len(row["items"])) for row in self.rows()))
        self.assertEqual({message["id"] for message in messages}, {line["id"] for line in trailer})
        for line in trailer:
            self.assertEqual("committed", self.ack(line).status)

    def test_a_hundred_reads_with_nothing_new_write_nothing(self):
        self.deliver(5)
        self.read()
        self.deliver(2, pair=Q)
        self.read("sess-b")
        before = {path.name: path.read_bytes() for path in self.directory.iterdir() if path.name.startswith("journal")}
        for number in range(100):
            messages, trailer, waiting = self.read(("sess-a", "sess-b", "sess-c")[number % 3])
            self.assertEqual(([], 7), (trailer, waiting["total"]))
        self.assertEqual(before, {path.name: path.read_bytes() for path in self.directory.iterdir()
                                  if path.name.startswith("journal")})

    def test_at_most_200_of_a_pair_oldest_first_and_it_says_how_many_wait(self):
        self.deliver(203)
        messages, trailer, waiting = self.read()
        self.assertEqual((200, 200, 203, 3), (len(messages), len(trailer), waiting["total"], waiting["not_listed"]))
        self.assertEqual(list(range(1, 201)), self.rows()[0]["items"])
        self.assertIn("3 more messages wait. Acknowledge some of these, then read the inbox again.", waiting["notices"])
        # The next read releases the rest, and what waits unseen never hides behind what was shown before.
        messages, trailer, waiting = self.read()
        self.assertEqual((200, 3, 3), (len(messages), len(trailer), waiting["not_listed"]))
        self.assertEqual({"new_with_token": 3, "shown_before": 197}, self.states(messages))

    def test_show_again_never_hides_a_message_that_was_never_shown(self):
        """The independent review's F8: a reader that only asks for new tokens never saw number 201."""
        self.deliver(200)
        self.read()
        self.deliver(3, start=201, note="unseen")
        messages, trailer, waiting = self.read(again=True)
        self.assertEqual((200, 200, 203, 3), (len(messages), len(trailer), waiting["total"], waiting["not_listed"]))
        self.assertEqual(list(range(1, 198)) + [201, 202, 203], self.rows()[-1]["items"])
        self.assertTrue({"unseen 201", "unseen 202", "unseen 203"} <= {message["note"] for message in messages})
        self.assertEqual("committed", self.ack(trailer[-1]).status)

    def test_long_names_shorten_a_showing_instead_of_failing_it(self):
        with mock.patch.object(cross_reserve, "_FOR_AN_OPEN_NUMBER", cross_reserve.Budget(0, 0)):  # A long number, and no history.
            self.deliver(200, start=10 ** 9)
        session = "s" * 256
        messages, trailer, waiting = self.read(session)
        self.assertTrue(100 < len(trailer) < 200, len(trailer))
        self.assertLessEqual(len(encode_frame(self.rows()[0])), 2048)
        self.assertEqual(200 - len(trailer), waiting["not_listed"])
        self.assertEqual("committed", self.ack(trailer[-1], session=session).status)


class EndedPairTests(ShowingCase):
    def end(self, pair):
        row = {"schema_version": 1, "kind": "cross_pair_revoked", "id": f"cross-pair-revoked-{pair}", "pair_id": pair,
               "cause": "local", "enable_id": ENABLE_ONE, "enable_generation": 1}
        records = [*self.journal.read_committed().records, row]
        return SimpleNamespace(records=records, pending=False, state="published", journal_id=ENABLE_ONE)

    def section(self, view, *, peek=False, node="peer"):
        self.directory.parent.joinpath("cross").mkdir(exist_ok=True)
        journal = SimpleNamespace(directory=self.directory, read_committed=lambda **_: view, append=self.journal.append,
                                  frame_arrived=lambda: None)
        with mock.patch("floati.cross_journal.CrossJournal.for_root", lambda root: journal):
            return inbox.inbox_section(self.root, node, session="sess-a", peek=peek,
                                       open_peer=lambda root: SimpleNamespace(journal=journal))

    def test_an_ended_pair_leaves_one_line_and_no_waiting_mail(self):
        self.deliver(3)
        self.read()
        self.deliver(2, start=4)
        self.deliver(1, start=9, node="another")
        view = self.end(P)
        left = {"remote_ended": [{"label": "desk", "pair_id": P, "count": 5, "copy":
                                  "5 messages from desk were not acknowledged when that pairing ended. Floati no longer shows them."}]}
        for peek in (False, True):
            self.assertEqual(left, self.section(view, peek=peek))
        self.assertEqual(6, inbox.unfinished_of(view.records, P))
        self.assertEqual({}, self.section(view, node="nobody"))

    def test_a_live_pair_beside_an_ended_one_is_shown_as_before(self):
        self.deliver(3)
        self.deliver(2, pair=Q)
        found = self.section(self.end(P), peek=True)
        self.assertEqual((2, 3), (len(found["remote_messages"]), found["remote_ended"][0]["count"]))
        self.assertTrue(all("lamp" in message["sender"] for message in found["remote_messages"]))
        self.assertNotIn("remote_ended", self.section(self.journal.read_committed(), peek=True))


class StateTests(ShowingCase):
    COMMAND = "--as peer --session {session} --show-again"

    def test_the_same_session_sees_it_again_without_a_token_and_the_old_token_works(self):
        self.deliver(1, note="keep")
        (first,), (line,), waiting = self.read()
        self.assertEqual(("new_with_token", "keep 1"), (first["showing"]["state"], first["note"]))
        self.deliver(1, start=2, note="fresh")
        messages, (second,), waiting = self.read()
        by_note = {message["note"]: message["showing"] for message in messages}
        self.assertEqual("new_with_token", by_note["fresh 2"]["state"])
        self.assertEqual(("shown_before", first["showing"]["shown_at"]),
                         (by_note["keep 1"]["state"], by_note["keep 1"]["shown_at"]))
        self.assertTrue(by_note["keep 1"]["command"].endswith(self.COMMAND.format(session="sess-a")))
        self.assertIn(f"Shown to this session at {first['showing']['shown_at']}. The token from then still works. If you no "
                      f"longer have it, run {waiting['command']}. That replaces the token.", waiting["notices"])
        self.assertEqual("committed", self.ack(line).status)
        self.assertEqual("committed", self.ack(second).status)

    def test_another_session_is_told_at_every_read_and_sees_no_content(self):
        self.deliver(2, note="secret")
        self.read()
        for _ in range(3):
            messages, trailer, waiting = self.read("sess-b")
            self.assertEqual({"shown_to_another_session": 2}, self.states(messages))
            self.assertEqual((2, 2, []), (waiting["shown_to_another_session"], waiting["total"], trailer))
            self.assertNotIn("secret", json.dumps([messages, waiting]))
            self.assertTrue(all(message["withheld"] for message in messages))
            self.assertEqual([f"2 messages were shown to another session of peer. To read them here, run "
                              f"{waiting['command']}. Tokens that session holds for them stop working."], waiting["notices"])
            self.assertTrue(waiting["command"].endswith(self.COMMAND.format(session="sess-b")))
        self.assertEqual(1, len(self.rows()))

    def test_show_again_replaces_every_older_token_for_whoever_asks(self):
        self.deliver(2)
        _, old, _ = self.read()
        messages, new, _ = self.read("sess-b", again=True)
        self.assertEqual({"new_with_token": 2}, self.states(messages))
        self.assertEqual(2, len(self.rows()))
        self.assertEqual("ack_session_mismatch", self.refused(lambda: self.ack(old[0])))
        self.assertEqual("cross_output_token_invalid", self.refused(lambda: self.ack(old[0], session="sess-b")))
        self.assertEqual("committed", self.ack(new[0], session="sess-b").status)
        self.assertEqual({"shown_to_another_session": 1}, self.states(self.read()[0]))

    def test_a_token_acknowledges_only_the_message_it_was_printed_for(self):
        self.deliver(3)
        _, trailer, _ = self.read()
        self.assertEqual(1, len({line["token"][:64] for line in trailer}), "one token, one row")
        for line in trailer:
            for other in trailer:
                if other is not line:
                    self.assertEqual("cross_output_token_invalid",
                                     self.refused(lambda: self.ack(line, message=other["id"])))
        for broken in (trailer[0]["token"][:64] + "0" * 16, "0" * 64 + trailer[0]["token"][64:]):
            self.assertEqual("cross_output_token_invalid", self.refused(lambda: self.ack(dict(trailer[0], token=broken))))
        self.assertEqual([], self.rows("remote_local_ack"))
        self.assertEqual("committed", self.ack(trailer[1]).status)

    def test_a_stored_message_that_changed_no_longer_fits_its_showing(self):
        self.deliver(2)
        self.read()
        records, showing = self.journal.read_committed().records, self.rows()[0]
        self.assertTrue(self.journal._still_lists(records, showing))
        for number in (1, 2):
            changed = [dict(row, envelope_digest="0" * 64) if row.get("delivery_seq") == number else row for row in records]
            self.assertFalse(self.journal._still_lists(changed, showing))

    def test_no_token_is_ever_in_the_journal(self):
        self.deliver(2)
        _, trailer, _ = self.read()
        stored = b"".join(path.read_bytes() for path in self.directory.iterdir() if path.is_file())
        for line in trailer:
            self.assertNotIn(line["token"][:64].encode(), stored)
            self.assertNotIn(line["token"][64:].encode(), stored)

    def test_schema_2_is_gone(self):
        self.deliver(1)
        row, = self.rows("remote_inbound")
        verifier = "e" * 64
        body = {"kind": SHOWN, "schema_version": 2, "id": "cross-completion-remote-presented-" + verifier,
                "worker_session_id": "sess-a", "presented_at": "2026-12-22T00:00:00.000Z", "token_sha256": verifier,
                "inbound_id": row["id"], **{key: row[key] for key in (
                    "enable_id", "enable_generation", "pair_id", "direction", "delivery_seq", "envelope_digest",
                    "local_message_id", "recipient")}}
        self.assertEqual("cross_priced_record_invalid", self.refused(
            lambda: self.journal.append(Capability("L", P, verb="present"), body)))


class CutOutputTests(ShowingCase):
    def test_output_closed_in_the_middle_has_written_no_token(self):
        from floati import cli

        self.deliver(3, note="long " * 500)
        self.deliver(2, pair=Q, note="other " * 500)
        with mock.patch("floati.cross_journal.CrossJournal.for_root", return_value=self.journal):
            section = inbox.inbox_section(self.root, "peer", session="sess-a", peek=False,
                                          open_peer=lambda root: SimpleNamespace(journal=self.journal))
        messages, trailer = section["remote_messages"], section["remote_trailer"]
        self.assertEqual((5, 5), (len(messages), len(trailer)))
        evidence = {"messages": [], **section}
        whole = io.StringIO()
        with redirect_stdout(whole):
            cli._emit("inbox", "ok", evidence, 0)
        text = whole.getvalue()
        first = min(text.index(line["token"]) for line in trailer)
        self.assertLess(max(text.index(message["note"]) + len(message["note"]) for message in messages), first)

        class Closed(io.StringIO):
            def write(self, data):
                room = limit - len(self.getvalue())
                super().write(data[:room])
                if len(data) > room:
                    raise BrokenPipeError
                return len(data)

        for limit in (0, 100, len(text) // 2, first):
            with self.subTest(limit=limit):
                cut = Closed()
                with redirect_stdout(cut), self.assertRaises(BrokenPipeError):
                    cli._emit("inbox", "ok", evidence, 0)
                self.assertEqual(limit, len(cut.getvalue()))
                for line in trailer:
                    self.assertNotIn(line["token"][:16], cut.getvalue())


class RaceTests(ShowingCase):
    """What another process does between this one's look and its write, made to happen there."""

    def between(self, act):
        """A journal of its own, which lets `act` run once just before its first append."""
        journal, real = CrossJournal(self.directory), None
        real = journal.append

        def append(*args, **options):
            journal.append = real
            act()
            return real(*args, **options)

        journal.append = append
        return journal

    def test_two_reads_at_once_release_once(self):
        for session, state in (("sess-a", "shown_before"), ("sess-b", "shown_to_another_session")):
            with self.subTest(loser=session):
                before = len(self.rows())
                self.deliver(1, start=before + 1)
                won = []
                messages, trailer, _ = self.read(session, journal=self.between(lambda: won.append(self.read()[1])))
                self.assertEqual(([], before + 1), (trailer, len(self.rows())))
                self.assertIn(state, self.states(messages))
                self.assertEqual("committed", self.ack(won[0][0]).status)

    def test_an_acknowledgement_that_comes_first_takes_its_message_out_of_show_again(self):
        self.deliver(2)
        _, old, _ = self.read()
        messages, new, _ = self.read(again=True, journal=self.between(lambda: self.ack(old[0])))
        self.assertEqual([old[1]["id"]], [line["id"] for line in new])
        self.assertEqual([[1, 2], [2]], [row["items"] for row in self.rows()])

    def test_two_show_agains_both_write_and_the_later_one_counts(self):
        self.deliver(1)
        self.read()
        early = []
        _, (late,), _ = self.read(again=True, journal=self.between(lambda: early.extend(self.read(again=True)[1])))
        self.assertEqual("cross_output_token_invalid", self.refused(lambda: self.ack(early[0])))
        self.assertEqual("committed", self.ack(late).status)
        self.assertEqual(3, len(self.rows()))

    def test_a_crash_before_the_row_shows_the_message_as_new_next_time(self):
        self.deliver(1)
        journal = CrossJournal(self.directory)
        journal.append = mock.Mock(side_effect=_Crash)
        with self.assertRaises(_Crash):
            self.read(journal=journal)
        self.assertEqual({"new_with_token": 1}, self.states(self.read()[0]))

    def test_no_room_for_a_new_showing_keeps_the_old_tokens(self):
        self.deliver(2)
        _, old, _ = self.read()
        journal = CrossJournal(self.directory)
        journal.append = lambda *args, **options: AppendResult("deferred", "x", code="cross_completion_deferred")
        messages, trailer, waiting = self.read(again=True, journal=journal)
        self.assertEqual(({"shown_before": 2}, []), (self.states(messages), trailer))
        self.assertIn("2 messages wait, but Floati could not record showing them (cross_completion_deferred). "
                      "Tokens you already have still work.", waiting["notices"])
        self.assertEqual("cross_completion_deferred", waiting["code"])
        self.assertEqual("committed", self.ack(old[0]).status)

    def refusing(self, *pairs):
        """A journal that refuses a showing for these pairs, as a full, blocked or stopping one does."""
        journal = CrossJournal(self.directory)
        real = journal.append

        def append(capability, *args, **options):
            if capability.pair_id in pairs:
                raise ProtocolRefusal("cross_pair_scope_refused", "this pair takes nothing")
            return real(capability, *args, **options)

        journal.append = append
        return journal

    def test_a_pair_that_refuses_hides_no_other_pair(self):
        for bad, good in ((P, Q), (Q, P)):
            with self.subTest(refusing=bad[:4]):  # One of these two comes first in the read, the other last.
                self.setUp()
                self.deliver(1, pair=good, note="old")
                _, (old,), _ = self.read()
                self.deliver(2, pair=bad, note="stuck")
                self.deliver(1, pair=good, start=2, note="new")
                messages, trailer, waiting = self.read(journal=self.refusing(bad))
                self.assertEqual({"new 2": "new_with_token", "old 1": "shown_before"},
                                 {message["note"]: message["showing"]["state"] for message in messages})
                self.assertEqual((4, 2, 2, "cross_pair_scope_refused"), (
                    waiting["total"], waiting["not_shown"], waiting["not_listed"], waiting["code"]))
                self.assertIn("2 messages wait, but Floati could not record showing them (cross_pair_scope_refused). "
                              "Tokens you already have still work.", waiting["notices"])
                self.assertNotIn("stuck", str(messages) + str(waiting))
                for line in (old, *trailer):
                    self.assertEqual("committed", self.ack(line).status)

    def test_a_refusing_pair_still_shows_what_it_showed_before(self):
        self.deliver(1, note="old")
        self.read()
        self.deliver(1, start=2, note="stuck")
        messages, trailer, waiting = self.read(journal=self.refusing(P))
        self.assertEqual((["old 1"], [], 1), ([message["note"] for message in messages], trailer, waiting["not_shown"]))

    def test_a_read_is_refused_only_when_no_pair_can_be_listed(self):
        self.deliver(1)
        self.deliver(1, pair=Q)
        self.assertEqual("cross_pair_scope_refused", self.refused(lambda: self.read(journal=self.refusing(P, Q))))
        self.assertEqual([], self.rows())

    def test_a_new_message_that_cannot_be_recorded_is_counted_and_not_shown(self):
        self.deliver(1, note="secret")
        journal = CrossJournal(self.directory)
        journal.append = lambda *args, **options: AppendResult("deferred", "x", code="cross_completion_deferred")
        messages, trailer, waiting = self.read(journal=journal)
        self.assertEqual(([], [], 1, 1), (messages, trailer, waiting["total"], waiting["not_shown"]))
        self.assertNotIn("secret", str(waiting))


class RoomTests(ShowingCase):
    def test_show_again_forever_keeps_a_fixed_number_of_rows(self):
        self.deliver(3)
        _, first, _ = self.read()
        self.assertEqual("committed", self.ack(first[0]).status)
        most = 0
        for _ in range(100):
            messages, trailer, _ = self.read(again=True)
            most = max(most, len(self.rows()))
        self.assertLessEqual(most, 34)  # 32 dead ones, the one an acknowledgement names, and the current one.
        self.assertGreater(most, 30)
        self.assertIn(shown(self.rows()[0])[0], {row["id"] for row in self.rows("remote_inbound")})
        self.assertEqual(self.rows("remote_local_ack")[0]["release_id"], self.rows()[0]["id"])
        for line in trailer:
            self.assertEqual("committed", self.ack(line).status)

    def test_what_a_compaction_drops_and_keeps(self):
        self.deliver(3)
        _, first, _ = self.read()                     # 1, 2, 3
        self.ack(first[0])                            # names the first showing
        self.read(again=True)                         # 2, 3: dead after the next one
        _, last, _ = self.read(again=True)            # 2, 3: current
        ids = [row["id"] for row in self.rows()]
        self.assertEqual({ids[1]}, dead_showings(self.journal.read_committed().records))
        self.journal.compact("L", SHOWINGS)
        self.assertEqual([ids[0], ids[2]], [row["id"] for row in self.rows()])
        for line in last:
            self.assertEqual("committed", self.ack(line).status)

    def test_a_pruned_prefix_takes_only_the_showings_that_end_in_it(self):
        self.deliver(2)
        _, first, _ = self.read()
        self.deliver(2, start=3)
        _, second, _ = self.read()
        for line in (*first, second[0]):
            self.ack(line)
        with mock.patch("floati.cross_journal.retirable_through", lambda prior, inbounds, scoped, **_: 3):
            self.journal.prune_receiver(Capability("L", P, verb="prune"), "S-to-T", 3)
        self.assertEqual([[3, 4]], [row["items"] for row in self.rows()])
        self.assertEqual("cross_output_token_invalid",
                         self.refused(lambda: self.ack(dict(second[1], token=second[1]["token"][:64] + "0" * 16))))
        self.assertEqual("committed", self.ack(second[1]).status)

    def test_a_message_that_came_before_a_disable_can_still_be_shown_and_acknowledged(self):
        self.deliver(2)
        _write(self.journal, "L", _optin("disable_started", "local"))
        _, trailer, _ = self.read()
        self.assertEqual(["committed", "committed"], [self.ack(line).status for line in trailer])

    def test_a_showing_gives_back_the_room_its_messages_reserved(self):
        from floati.cross_reserve import completion_hold, project

        self.deliver(3)
        before = completion_hold(project(self.journal.read_committed().records))[1].slots
        self.read()
        self.assertEqual(before - 3, completion_hold(project(self.journal.read_committed().records))[1].slots)


class CommandTests(TestCase):
    """The exit code and the flag, with the section replaced."""

    def setUp(self):
        from tests import test_net_ask_1

        self.fleet = test_net_ask_1.NetAsk1Tests()
        self.fleet.setUp()
        self.addCleanup(self.fleet.doCleanups)

    def _inbox(self, section, *extra):
        from floati import cli

        with mock.patch("floati.cross_inbox.inbox_section", section):
            return cli._inbox(cli._parser().parse_args(["inbox", "--root", str(self.fleet.fleet), "--as", "blue", *extra]))

    def test_anything_that_waits_is_never_silence(self):
        for evidence, status in (({"remote_messages": [], "remote_waiting": {"total": 1}}, "ok"),
                                 ({"remote_pending": {"code": "x", "count": 2}}, "degraded"),
                                 ({"remote_pending": {"code": "x", "count": None}}, "degraded"),
                                 ({}, "intentional_silence")):
            with self.subTest(evidence=evidence):
                self.assertEqual(status, self._inbox(lambda *args, **options: evidence, "--peek")[0])

    def test_show_again_reaches_the_section_and_never_joins_peek(self):
        seen = []

        def section(root, node, *, session, peek, open_peer, again, local_mail):
            seen.append((session, peek, again))
            return {}

        self._inbox(section, "--peek")
        self.assertEqual([(None, True, False)], seen)
        status, evidence, _ = self._inbox(section, "--peek", "--show-again")
        self.assertEqual("inbox_mode_invalid", evidence["code"])
        self.assertEqual(1, len(seen))
