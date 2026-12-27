"""NET-CROSS-PRUNE-1 and NET-CROSS-STATUS-USAGE-1: `floati cross prune` as designed, with (A2), and status usage.

Design l.2882 (prune is a person's class-L act), l.2263 and l.4211 (the archive at a path the person names), l.2217
(the archive and its folder synced before the successor), R7.6 l.1273 and R8.3 l.1037 (the replaced source group;
ruled to hold the key's attempts and peer receipt), R5.4 l.2318 (prune carries the session maxima).
"""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

import tests  # noqa: F401  Pin HOME before any product import resolves a path.
from floati.errors import ProtocolRefusal
import tests.test_cross_lan as lan
import tests.test_cross_optin as optin
from tests import test_cross_peer as peer_tests
from tests.temp_roots import REAL_TEMP_ROOT

_STAMP = datetime(2026, 11, 25, tzinfo=timezone.utc)
PAIR_BYTES_PER_SLOT_CEILING = 1 << 20  # Far above any row's charge, so bytes never bind in the slot-bound case.


def _census(directory):
    return sorted((path.name, path.read_bytes()) for path in Path(directory).iterdir() if path.is_file())


class CrossPruneTests(unittest.TestCase):
    """Two installed peers over cleartext; durably refused deliveries, which retire without a worker."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = peer_tests.InstalledPeerClearTests.setUp
    _roots = peer_tests.InstalledPeerClearTests._roots
    _peer = peer_tests.InstalledPeerClearTests._peer
    _send = peer_tests.InstalledPeerClearTests._send
    _rows = peer_tests.InstalledPeerClearTests._rows
    _cut = peer_tests.InstalledPeerClearTests._cut

    def pair(self, sends=5):
        from floati.cross_authority import Capability

        roots = self._roots(allow=())
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        for number in range(1, sends + 1):
            status, _ = self._send(roots, caller, str(number), peer_tests._request(pair, note=f"n {number}"))
            self.assertEqual("refused_remote", status.outcome)
        return roots, caller

    def folder(self):
        from floati.root import FloatiRoot

        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        (base / "fleet").mkdir(mode=0o700)
        return FloatiRoot.open_direct_home(base / "fleet"), base

    def prune(self, backend, pair, archive, root, *, withdraw=False, **services):
        """The installed `cross prune`, with this backend's services behind `_peer`."""
        from floati import cross_pair_installed
        from floati.cli import main

        peer = self._peer(backend, **services)
        out, self.said = StringIO(), StringIO()
        with mock.patch.object(cross_pair_installed, "_peer", return_value=peer), redirect_stdout(out), redirect_stderr(self.said):
            code = main(["cross", "prune", "--root", str(root.tenant_home), "--pair-id", pair,
                         "--archive", str(archive), *(["--withdraw"] if withdraw else [])])
        return code, json.loads(out.getvalue())["evidence"]

    def test_prune_retires_received_then_sent_history_into_the_named_archive(self):
        from floati import cross_pair_installed as installed

        roots, caller = self.pair()
        receiver, sender, pair = roots
        root, base = self.folder()
        internal_before = {path.name for path in Path(receiver.directory).glob("archive-*.jsonl")}
        code, evidence = self.prune(receiver, pair, base / "received.jsonl", root)
        self.assertEqual(0, code, evidence)
        self.assertEqual([installed.PRUNE_RECEIVED.format(count=5, label="peer", archive=base / "received.jsonl")],
                         evidence["copy"])
        internal, = {path.name for path in Path(receiver.directory).glob("archive-*.jsonl")} - internal_before
        # The person's file holds exactly the rows the committed archive holds.
        self.assertEqual((Path(receiver.directory) / internal).read_bytes(), (base / "received.jsonl").read_bytes())
        # The next send carries the receiver's frontier back; then the sender retires its side.
        self.assertEqual("refused_remote", self._send(roots, caller, "6", peer_tests._request(pair, note="n 6"))[0].outcome)
        code, evidence = self.prune(sender, pair, base / "sent.jsonl", root)
        self.assertEqual(0, code, evidence)
        self.assertEqual([installed.PRUNE_SENT.format(count=5, label="peer")], evidence["copy"])
        archived = [json.loads(line) for line in (base / "sent.jsonl").read_bytes().splitlines()]
        self.assertEqual(5, sum(row["kind"] == "remote_outbound" for row in archived))
        # A retried retired key resolves from its replay; it is never dialled again.
        retry, served = self._send(roots, caller, "1", peer_tests._request(pair, note="n 1"))
        self.assertEqual(("refused_remote", []), (retry.outcome, served))

    def test_a_question_does_not_stop_the_senders_prune_for_good(self):
        from floati.cross_authority import Capability

        roots, caller = self.pair(sends=1)
        receiver, sender, pair = roots
        question = peer_tests._request(pair, note="made-up question")
        question["verb"], question["envelope_fields"]["kind"] = "ask", "ask_question"
        self.assertEqual("refused_remote", self._send(roots, Capability("L", pair, verb="ask"), "2", question)[0].outcome)
        self._send(roots, caller, "3", peer_tests._request(pair, note="n 3"))
        root, base = self.folder()
        self.assertEqual(3, self.prune(receiver, pair, base / "received.jsonl", root)[1]["received"]["retired"])
        self._send(roots, caller, "4", peer_tests._request(pair, note="n 4"))
        self.assertEqual(3, self.prune(sender, pair, base / "sent.jsonl", root)[1]["sent"]["retired"])

    def test_the_sender_retires_the_whole_replaced_group_and_the_sessions_only_it_named(self):
        from floati.cross_reserve import project

        roots, caller = self.pair()
        receiver, sender, pair = roots
        root, base = self.folder()
        self.prune(receiver, pair, base / "received.jsonl", root)
        self._send(roots, caller, "6", peer_tests._request(pair, note="n 6"))
        before = project(self._rows(sender)).pair_data[pair]
        self.prune(sender, pair, base / "sent.jsonl", root)
        rows = self._rows(sender)
        kinds = [row["kind"] for row in rows]
        # Only the carrier send's group survives, beside the five replays (A2, R8.3 l.1037).
        for kind in ("remote_outbound", "remote_attempt", "remote_transport_attempt", "remote_peer_receipt",
                     "remote_session_opened"):
            self.assertEqual(1, kinds.count(kind), kind)
        self.assertEqual(5, kinds.count("remote_sender_replay"))
        archived = [json.loads(line)["kind"] for line in (base / "sent.jsonl").read_bytes().splitlines()]
        self.assertEqual({"remote_outbound": 5, "remote_attempt": 5, "remote_transport_attempt": 5,
                          "remote_peer_receipt": 5, "remote_session_opened": 5},
                         {kind: archived.count(kind) for kind in set(archived)})
        # The price: the successor is the fold over what remains. Before: six groups of two slots and the
        # witnessed frontier (a data row, one slot). After: the carrier's two, five replays at one slot each
        # (R8.3), and that frontier. The rows of its connections cost the pair nothing (R12 Am5.17). The floor marker is a controller row and carries no pair charge.
        after = project(rows).pair_data[pair]
        self.assertEqual((13, 8), (before.slots, after.slots))
        self.assertLess(after.bytes, before.bytes)
        # The carried session maxima survive in the successor link (R5.4).
        link, = [row for row in rows if row["kind"] == "cross_journal_link"]
        self.assertTrue(link.get("gate_maxima"), link)

    def test_sent_history_waits_for_the_peers_prune_and_nothing_changes(self):
        from floati import cross_pair_installed as installed

        roots, _ = self.pair()
        _, sender, pair = roots
        root, base = self.folder()
        before = _census(sender.directory)
        code, evidence = self.prune(sender, pair, base / "sent.jsonl", root)
        self.assertEqual(0, code, evidence)
        self.assertEqual([installed.PRUNE_SENT_WAITING.format(label="peer")], evidence["copy"])
        self.assertEqual(before, _census(sender.directory))
        self.assertFalse((base / "sent.jsonl").exists())

    def test_prune_refuses_before_any_change(self):
        from floati import cross_pair_installed as installed

        roots, _ = self.pair(sends=2)
        receiver, _, pair = roots
        root, base = self.folder()
        (base / "taken.jsonl").write_bytes(b"kept\n")
        cases = (
            ("cross_prune_archive_exists", base / "taken.jsonl", pair,
             installed.PRUNE_ARCHIVE_EXISTS.format(archive=base / "taken.jsonl"), installed.PRUNE_ARCHIVE_EXISTS_REMEDY),
            ("cross_prune_archive_invalid", base / "missing" / "a.jsonl", pair,
             installed.PRUNE_ARCHIVE_INVALID.format(archive=base / "missing" / "a.jsonl"),
             installed.PRUNE_ARCHIVE_INVALID_REMEDY),
            ("cross_prune_archive_invalid", Path(receiver.directory) / "inside.jsonl", pair,
             installed.PRUNE_ARCHIVE_INVALID.format(archive=Path(receiver.directory) / "inside.jsonl"),
             installed.PRUNE_ARCHIVE_INVALID_REMEDY),
            ("cross_prune_pair_unknown", base / "a.jsonl", "f" * 32, installed.PRUNE_PAIR_UNKNOWN.format(pair="f" * 32),
             installed.PRUNE_PAIR_UNKNOWN_REMEDY),
        )
        for code_name, archive, pair_id, detail, remedy in cases:
            with self.subTest(code=code_name, archive=str(archive)):
                before = _census(receiver.directory)
                code, evidence = self.prune(receiver, pair_id, archive, root)
                self.assertEqual((20, code_name, detail, remedy),
                                 (code, evidence["code"], evidence["detail"], evidence.get("remedy")))
                self.assertEqual(before, _census(receiver.directory))
                self.assertEqual(b"kept\n", (base / "taken.jsonl").read_bytes())

    def test_an_existing_archive_is_refused_up_front_even_with_nothing_to_retire(self):
        """F10a: the named file is checked before anything else; nothing to retire never reaches an O_EXCL create."""
        from floati import cross_pair_installed as installed

        roots, _ = self.pair(sends=0)
        receiver, _, pair = roots
        root, base = self.folder()
        (base / "taken.jsonl").write_bytes(b"kept\n")
        before = _census(receiver.directory)
        code, evidence = self.prune(receiver, pair, base / "taken.jsonl", root)
        self.assertEqual((20, "cross_prune_archive_exists",
                          installed.PRUNE_ARCHIVE_EXISTS.format(archive=base / "taken.jsonl")),
                         (code, evidence.get("code"), evidence.get("detail")))
        self.assertEqual(before, _census(receiver.directory))
        self.assertEqual(b"kept\n", (base / "taken.jsonl").read_bytes())

    def test_the_named_archive_is_synced_before_the_successor_is_published(self):
        from floati import cross_pair_installed as installed
        from floati.cross_authority import Capability
        from floati.cross_journal import CrossJournal

        roots, _ = self.pair(sends=2)
        receiver, _, pair = roots
        _, base = self.folder()
        journal = self._peer(receiver).journal
        incoming = installed._incoming(journal.lookup_pair(pair)["activation"]["role"])
        # A crash at publication (l.2217): the person's file already holds every row the prune would retire.
        with mock.patch.object(CrossJournal, "_publish_handoff", side_effect=OSError("crash at publication")),\
                journal.named_archive(base / "a.jsonl") as named, self.assertRaises(OSError):
            journal.prune_receiver(Capability("L", pair, verb="prune"), incoming, 2**53 - 1, archive=named)
        archived = [json.loads(line)["kind"] for line in (base / "a.jsonl").read_bytes().splitlines()]
        self.assertEqual(2, archived.count("remote_inbound"))

    def test_a_file_placed_after_the_check_is_refused_and_never_appended_to(self):
        from floati import cross_pair_installed as installed
        from floati.cross_authority import Capability

        roots, _ = self.pair(sends=2)
        receiver, _, pair = roots
        _, base = self.folder()
        journal = self._peer(receiver).journal
        incoming = installed._incoming(journal.lookup_pair(pair)["activation"]["role"])
        before = _census(receiver.directory)
        with journal.named_archive(base / "a.jsonl") as named:
            (base / "a.jsonl").write_bytes(b"theirs\n")
            with self.assertRaises(ProtocolRefusal) as refused:
                journal.prune_receiver(Capability("L", pair, verb="prune"), incoming, 2**53 - 1, archive=named)
        self.assertEqual("cross_prune_archive_exists", refused.exception.code)
        self.assertEqual(b"theirs\n", (base / "a.jsonl").read_bytes())
        self.assertEqual(before, _census(receiver.directory))

    def test_a_folder_swapped_after_the_check_is_never_followed(self):
        from floati import cross_pair_installed as installed
        from floati.cross_authority import Capability

        roots, _ = self.pair(sends=2)
        receiver, _, pair = roots
        _, base = self.folder()
        (base / "named").mkdir()
        journal = self._peer(receiver).journal
        incoming = installed._incoming(journal.lookup_pair(pair)["activation"]["role"])
        with journal.named_archive(base / "named" / "a.jsonl") as named:
            # The checked folder moves away and a link into the cross folder takes its name.
            (base / "named").rename(base / "moved")
            os.symlink(receiver.directory, base / "named")
            journal.prune_receiver(Capability("L", pair, verb="prune"), incoming, 2**53 - 1, archive=named)
        self.assertFalse((Path(receiver.directory) / "a.jsonl").exists())
        archived = [json.loads(line)["kind"] for line in (base / "moved" / "a.jsonl").read_bytes().splitlines()]
        self.assertEqual(2, archived.count("remote_inbound"))

    def test_the_archive_check_walks_up_from_the_pinned_folder(self):
        roots, _ = self.pair(sends=1)
        receiver, _, _ = roots
        _, base = self.folder()
        journal = self._peer(receiver).journal
        # A link from outside into the cross folder: the path looks outside, the folder it opens is inside.
        os.symlink(receiver.directory, base / "looks-outside")
        with self.assertRaises(ProtocolRefusal) as refused, journal.named_archive(base / "looks-outside" / "a.jsonl"):
            pass
        self.assertEqual("cross_prune_archive_invalid", refused.exception.code)

    def capped(self, side, pair):
        """This side's pair limit set to exactly what it uses: no send fits (Addendum A's trap)."""
        from floati import cross_reserve
        from floati.cross_reserve import Budget, project

        used = project(self._rows(side)).pair_data[pair]
        return mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(cross_reserve.PAIR_DATA_BUDGET.bytes, used.slots))

    def test_a_sender_at_its_cap_with_nothing_back_is_told_it_is_stuck(self):
        from floati import cross_pair_installed as installed

        roots, caller = self.pair()
        receiver, sender, pair = roots
        root, base = self.folder()
        with self.capped(sender, pair):
            with self.assertRaises(ProtocolRefusal) as refused:
                self._send(roots, caller, "6", peer_tests._request(pair, note="n 6"))
            self.assertEqual("cross_storage_cap", refused.exception.code)
            self.prune(receiver, pair, base / "received.jsonl", root)
            before = _census(sender.directory)
            code, evidence = self.prune(sender, pair, base / "sent.jsonl", root)
        self.assertEqual(0, code, evidence)
        self.assertEqual([installed.PRUNE_SENT_STUCK.format(label="peer"),
                          installed.PRUNE_SENT_STUCK_REMEDY.format(label="peer")], evidence["copy"])
        self.assertTrue(evidence["sent"]["stuck"])
        self.assertEqual(before, _census(sender.directory))
        self.assertFalse((base / "sent.jsonl").exists())

    def test_a_sender_at_its_cap_whose_frontier_came_back_prunes(self):
        from floati import cross_pair_installed as installed

        roots, caller = self.pair()
        receiver, sender, pair = roots
        root, base = self.folder()
        self.prune(receiver, pair, base / "received.jsonl", root)
        self._send(roots, caller, "6", peer_tests._request(pair, note="n 6"))
        with self.capped(sender, pair):
            code, evidence = self.prune(sender, pair, base / "sent.jsonl", root)
        self.assertEqual(0, code, evidence)
        self.assertEqual([installed.PRUNE_SENT.format(count=5, label="peer")], evidence["copy"])
        self.assertFalse(evidence["sent"]["stuck"])

    def test_stuck_means_even_the_cheapest_send_is_refused(self):
        from floati import cross_pair_installed as installed
        from floati import cross_reserve
        from floati.cross_coordinates import envelope_id
        from floati.cross_delivery import sender_replay_price
        from floati.cross_reserve import Budget, project

        roots, caller = self.pair()
        _, sender, pair = roots
        rows = self._rows(sender)
        used = project(rows).pair_data[pair]
        last = [row for row in rows if row["kind"] == "remote_outbound"][-1]
        direction, number = last["direction"], last["delivery_seq"] + 1
        floor = sender_replay_price(dict(last, idempotency_key="k", verb="ask", delivery_seq=number,
                                         envelope_id=envelope_id(pair, direction, number)))

        def room(extra):
            left = cross_reserve._for_a_message(project(rows), dict(last, delivery_seq=number), pair)  # R12 Am5.16.
            return mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET",
                                     Budget(used.bytes + extra + left.bytes, used.slots + 1 + left.slots))

        with room(floor):
            self.assertFalse(installed.sender_capped(rows, pair, direction))
        with room(floor - 1):
            self.assertTrue(installed.sender_capped(rows, pair, direction))
            # The claim the stuck line makes: the shortest key and a one-letter note are refused at the cap.
            with self.assertRaises(ProtocolRefusal) as refused:
                self._send(roots, caller, "k", peer_tests._request(pair, note="x"))
        self.assertEqual("cross_storage_cap", refused.exception.code)

    def test_the_waiting_line_names_a_send_from_this_machine(self):
        from floati import cross_pair_installed as installed

        # Addendum B at composition: with the R6.7 frontier fix composed, a send or ask from EITHER machine
        # carries the frontier back, so the line names both directions.
        self.assertIn("either machine sends or asks the other again", installed.PRUNE_SENT_WAITING)
        self.assertNotIn("between the two machines", installed.PRUNE_SENT_WAITING)

    def test_a_pending_journal_refuses_with_the_repair_remedy(self):
        from floati import cross_pair_installed as installed
        from floati.cross_journal import CrossJournal

        roots, _ = self.pair(sends=1)
        receiver, _, pair = roots
        root, base = self.folder()
        pending = ProtocolRefusal("cross_publication_pending", "the root needs maintenance")
        with mock.patch.object(CrossJournal, "prune_receiver", side_effect=pending):
            code, evidence = self.prune(receiver, pair, base / "a.jsonl", root)
        self.assertEqual((20, "cross_publication_pending"), (code, evidence["code"]))
        self.assertEqual(installed.PRUNE_PENDING.format(root=root.tenant_home), evidence["detail"])
        self.assertFalse((base / "a.jsonl").exists())


class StatusUsageTests(unittest.TestCase):
    """NET-CROSS-STATUS-USAGE-1: use against both limits, and a whole-day estimate from the recent rate."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = peer_tests.InstalledPeerClearTests.setUp
    _roots = peer_tests.InstalledPeerClearTests._roots
    _peer = peer_tests.InstalledPeerClearTests._peer
    _send = peer_tests.InstalledPeerClearTests._send
    _rows = peer_tests.InstalledPeerClearTests._rows
    _cut = peer_tests.InstalledPeerClearTests._cut
    pair = CrossPruneTests.pair

    def test_usage_counts_both_limits_and_estimates_whole_days(self):
        from floati import cross_pair_installed as installed
        from floati.cross_reserve import PAIR_DATA_BUDGET, project

        roots, _ = self.pair()
        _, sender, pair = roots
        rows = self._rows(sender)
        used = project(rows).pair_data[pair]
        usage = installed.pair_usage(rows, pair, "peer", now=_STAMP + timedelta(days=1))
        self.assertEqual((used.bytes, used.slots, PAIR_DATA_BUDGET.bytes, PAIR_DATA_BUDGET.slots, 5),
                         (usage["data_bytes"], usage["data_slots"], usage["limit_bytes"], usage["limit_slots"],
                          usage["recent_messages"]))
        self.assertIs(int, type(usage["days_left"]))
        self.assertTrue(usage["estimate"])
        # Addendum B: decimal MB, one decimal place; the shipped limit reads 3.7, never the binary 3.5.
        self.assertEqual([installed.USAGE.format(label="peer", used=f"{used.bytes / 1_000_000:.1f}", limit="3.7",
                                                 records=used.slots, record_limit=PAIR_DATA_BUDGET.slots),
                          installed.USAGE_DAYS_LEFT.format(days=usage["days_left"])], usage["copy"])
        # Five messages a week at this average charge: whole days, never a fraction.
        per_message = used.bytes / 5, used.slots / 5
        expected = min(int((PAIR_DATA_BUDGET.bytes - used.bytes) / (per_message[0] * 5 / 7)),
                       int((PAIR_DATA_BUDGET.slots - used.slots) / (per_message[1] * 5 / 7)))
        self.assertEqual(expected, usage["days_left"])

    def test_the_estimate_is_the_sooner_of_the_two_limits(self):
        from floati import cross_reserve
        from floati import cross_pair_installed as installed
        from floati.cross_reserve import Budget, project

        roots, _ = self.pair()
        _, sender, pair = roots
        rows = self._rows(sender)
        used = project(rows).pair_data[pair]
        # Bytes bind first at the shipped limits; with room in bytes and few records, records bind.
        tight = Budget(100 * PAIR_BYTES_PER_SLOT_CEILING, used.slots + 7)
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", tight):
            usage = installed.pair_usage(rows, pair, "peer", now=_STAMP + timedelta(days=1))
        self.assertEqual(int(7 / (used.slots / 5 * 5 / 7)), usage["days_left"])
        self.assertEqual(tight.slots, usage["limit_slots"])

    def test_megabytes_are_decimal_with_one_place(self):
        from floati import cross_pair_installed as installed

        # Binary units would read 1,500,000 bytes as 1.4 and the limit as 3.5; decimal reads 1.5 and 3.7.
        cases = ((0, "0.0"), (49_999, "0.0"), (50_000, "0.1"), (1_048_576, "1.0"), (1_500_000, "1.5"),
                 (3_670_016, "3.7"), (58_720_256, "58.7"))
        self.assertEqual([text for _, text in cases], [installed._megabytes(count) for count, _ in cases])

    def usage_under(self, budget):
        from floati import cross_reserve
        from floati import cross_pair_installed as installed

        roots, _ = self.pair()
        _, sender, pair = roots
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", budget):
            return installed.pair_usage(self._rows(sender), pair, "peer", now=_STAMP + timedelta(days=1))

    def test_the_warning_fires_at_80_percent_of_bytes_alone(self):
        from floati import cross_pair_installed as installed
        from floati.cross_reserve import Budget, project

        roots, _ = self.pair()
        _, sender, pair = roots
        used = project(self._rows(sender)).pair_data[pair]
        slots = used.slots * 10  # Records far below their line.
        at = self.usage_under(Budget(used.bytes * 5 // 4, slots))
        self.assertTrue(at["warning"])
        self.assertEqual(installed.USAGE_WARNING.format(label="peer", pct=at["percent_full"]), at["copy"][1])
        self.assertEqual(80, at["percent_full"])
        below = self.usage_under(Budget(used.bytes * 5 // 4 + 1, slots))
        self.assertFalse(below["warning"])
        self.assertNotIn(installed.USAGE_WARNING.format(label="peer", pct=below["percent_full"]), below["copy"])

    def test_the_warning_fires_at_80_percent_of_records_alone(self):
        from floati import cross_pair_installed as installed
        from floati.cross_reserve import Budget, project

        roots, _ = self.pair()
        _, sender, pair = roots
        used = project(self._rows(sender)).pair_data[pair]
        room = used.bytes * 10  # Bytes far below their line.
        at = self.usage_under(Budget(room, used.slots * 5 // 4))
        self.assertTrue(at["warning"])
        self.assertEqual(installed.USAGE_WARNING.format(label="peer", pct=at["percent_full"]), at["copy"][1])
        below = self.usage_under(Budget(room, used.slots * 5 // 4 + 1))
        self.assertFalse(below["warning"])
        self.assertEqual(2, len(below["copy"]))

    def test_doctor_warns_for_each_filling_pair_and_reads_no_root_without_a_cross_folder(self):
        from floati import cross_pair_installed as installed
        from floati import cross_reserve
        from floati import doctor
        from floati.cross_reserve import Budget, project

        roots, _ = self.pair()
        _, sender, pair = roots
        root, _ = CrossPruneTests.folder(self)
        now = _STAMP + timedelta(days=1)
        with mock.patch.object(installed, "_backend", side_effect=AssertionError("opened")):
            self.assertEqual([], doctor.project_cross_history_findings(root, now))
        (root.tenant_home / "cross").mkdir()
        used = project(self._rows(sender)).pair_data[pair]
        journal = self._peer(sender).journal
        with mock.patch.object(installed, "_backend", return_value=(None, journal)),\
                mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(used.bytes * 5 // 4, used.slots * 10)):
            finding, = doctor.project_cross_history_findings(root, now)
        self.assertEqual(("cross_history_filling", "warning"), (finding["code"], finding["severity"]))
        self.assertEqual(installed.USAGE_WARNING.format(label="peer", pct=80), finding["detail"])
        unavailable = ProtocolRefusal("cross_key_store_unavailable", "no store")
        with mock.patch.object(installed, "_backend", side_effect=unavailable):
            finding, = doctor.project_cross_history_findings(root, now)
        self.assertEqual(("cross_history_usage", "warning"), (finding["code"], finding["severity"]))
        self.assertEqual({"state": "UNKNOWN", "reason": "cross_key_store_unavailable"}, json.loads(finding["detail"]))

    def test_no_message_in_the_last_seven_days_gives_no_estimate(self):
        from floati import cross_pair_installed as installed

        roots, _ = self.pair(sends=1)
        _, sender, pair = roots
        usage = installed.pair_usage(self._rows(sender), pair, "peer", now=_STAMP + timedelta(days=8))
        self.assertEqual((None, 0), (usage["days_left"], usage["recent_messages"]))
        self.assertEqual(installed.USAGE_NO_RECENT, usage["copy"][-1])

    def test_cross_status_shows_each_pairs_usage(self):
        from floati.cross_reserve import PAIR_DATA_BUDGET

        helper = optin.InstalledPairingTests("test_status_and_exact_id_unpair_report_paired_and_revoked_receipts_and_dispose_material")
        helper.setUp()
        self.addCleanup(helper.doCleanups)
        root, store = helper.enabled()
        helper.paired(root, store, "one")
        with helper.backend(root, store):
            code, status = helper.run_cli(root, "status")
        self.assertEqual(0, code, status)
        row, = status["pairs"]
        self.assertEqual((PAIR_DATA_BUDGET.bytes, PAIR_DATA_BUDGET.slots, 0, None),
                         (row["usage"]["limit_bytes"], row["usage"]["limit_slots"], row["usage"]["recent_messages"],
                          row["usage"]["days_left"]))


class RetainedUsageTests(unittest.TestCase):
    """Local journal allocations stop before dialing. Status must follow the exact ID's publication."""

    def setUp(self):
        from floati import cross_optin

        self.case = optin.InstalledPairingTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root, self.store = self.case.enabled()
        self.journal, self.inventory = cross_optin._journal(
            self.root, self.store, self.case.installed(self.store, self.root), approve=lambda *_: False,
            prove_pair_material=lambda record, *, phase: phase == "traffic",
            authorize_local_send=lambda capability, sender: sender == "local")

    def cli(self, *args, store=None):
        with self.case.backend(self.root, store or self.store):
            return self.case.run_cli(self.root, *args)

    def charged(self, digit):
        from floati.cross_authority import Capability

        pair, _ = self.case.paired(self.root, self.store, "reused", pair_id=digit * 32)
        request = peer_tests._request(pair, note="retained")
        request["envelope_fields"]["direction"] = "S-to-T"
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for i in range(4):
            result = self.journal.allocate_outbound(Capability("L", pair, verb="send"), str(i), request, stamp)
            self.assertEqual("committed", result.status)
        return pair

    def test_revoked_prune_refuses_but_the_same_label_is_published(self):
        from floati import cross_optin, cross_pair_installed as installed, cross_reserve, doctor
        from tests.cross_journal_harness import snapshot

        old = self.charged("1")
        before = self.journal.read_committed(require_settled=True)
        retained = [r for r in before.records if r["kind"] == "remote_outbound"]
        self.assertEqual(4, len(retained))
        self.assertEqual(0, self.cli("unpair", "--pair-id", old)[0])
        new = self.charged("2")
        after = self.journal.read_committed(require_settled=True)
        self.assertTrue(retained == [r for r in after.records if r["kind"] == "remote_outbound" and r["pair_id"] == old])
        archive = self.case.directory / "archive"
        saved = snapshot(self.journal.directory)
        for pair, expected in ((old, (20, "cross_prune_pair_unknown")), (new, (0, "unchanged"))):
            code, result = self.cli("prune", "--pair-id", pair, "--archive", str(archive))
            self.assertEqual(expected, (code, result.get("code", result.get("state"))))
            self.assertFalse(archive.exists())
            self.assertTrue(saved == snapshot(self.journal.directory))

        code, normal = self.cli("status")
        self.assertEqual(0, code)
        used = self.case.pair_row(normal, old)["usage"]["data_bytes"]
        self.assertGreater(used, 0)
        # Adjust only the read's denominator. One more unit of room falls below the line.
        for limit in ("bytes", "records"):
            for extra in (0, 1):
                budget = (cross_reserve.Budget(used * 5 // 4 + extra, 40) if limit == "bytes"
                          else cross_reserve.Budget(1_500_000, 5 + extra))
                with self.subTest(limit=limit, extra=extra), mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", budget):
                    code, status = self.cli("status")
                    self.assertEqual(0, code)
                    revoked, live = [self.case.pair_row(status, p) for p in (old, new)]
                    self.assertEqual(("revoked", "published"), (revoked["state"], live["state"]))
                    self.assertEqual(("reused", "reused"), (revoked["label"], live["label"]))
                    history, current = [dict(row["usage"]) for row in (revoked, live)]
                    past, present = history.pop("copy"), current.pop("copy")
                    self.assertEqual(current, history)
                    self.assertEqual((used, 4, 4, True, extra == 0),
                                     tuple(history[k] for k in ("data_bytes", "data_slots", "recent_messages",
                                                                "estimate", "warning")))
                    self.assertIsInstance(history["days_left"], int)
                    line = installed.USAGE.format(label="reused", used="0.0", limit="0.0" if limit == "bytes" else "1.5",
                                                  records=4, record_limit=budget.slots)
                    warning = installed.USAGE_WARNING.format(label="reused", pct=80)
                    self.assertEqual([line] + ([] if extra else [warning]) +
                                     [installed.USAGE_DAYS_LEFT.format(days=current["days_left"])], present)
                    with self.case.backend(self.root, self.store):
                        now = datetime.now(timezone.utc)
                        warnings = installed.history_warnings(self.root, now=now)
                        findings = doctor.project_cross_history_findings(self.root, now)
                    self.assertTrue([p for p, _, _ in warnings] == ([] if extra else [new]))
                    self.assertEqual([] if extra else [warning], [f["detail"] for f in findings])
                    self.assertEqual([line] if extra else [line, "This history is 80% full."], past)
        self.assertTrue(saved == snapshot(self.journal.directory))
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", cross_reserve.Budget(1_500_000, 4)),\
                mock.patch.object(cross_optin, "repair_store", return_value={}):
            code, repaired = self.cli("status", "--repair")
        self.assertEqual((0, "repaired"), (code, repaired["state"]))
        self.assertEqual(["reused: 0.0 of 1.5 MB and 4 of 4 records used.", "This history is 100% full."],
                         self.case.pair_row(repaired, old)["usage"]["copy"])
        self.assertEqual(installed.USAGE_WARNING.format(label="reused", pct=100),
                         self.case.pair_row(repaired, new)["usage"]["copy"][1])

    def test_published_history_before_stop_during_stop_and_after_reenable(self):
        from floati import cross_installed, cross_optin, cross_pair_installed as installed, cross_reserve, doctor
        from floati.cross_journal import CrossJournal
        from tests.cross_journal_harness import snapshot

        pair = self.charged("1")
        used = self.case.pair_row(self.cli("status")[1], pair)["usage"]["data_bytes"]
        expected = {}

        def check(current, phase):
            stopped = phase == "stopped"
            for limit in ("bytes", "records"):
                for extra in (0, 1):
                    budget = (cross_reserve.Budget(used * 5 // 4 + extra, 40) if limit == "bytes"
                              else cross_reserve.Budget(1_500_000, 5 + extra))
                    with self.subTest(phase=phase, limit=limit, extra=extra),\
                            mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", budget):
                        saved = snapshot(self.journal.directory)
                        code, status = self.cli("status")
                        row = self.case.pair_row(status, current)
                        self.assertEqual((0, "published", "reused"), (code, row["state"], row["label"]))
                        with self.case.backend(self.root, self.store):
                            findings = doctor.project_cross_history_findings(self.root, datetime.now(timezone.utc))
                        self.assertTrue(saved == snapshot(self.journal.directory))
                        with mock.patch.object(cross_optin, "repair_store", return_value={}):
                            code, repaired = self.cli("status", "--repair")
                        self.assertEqual((0, "repaired"), (code, repaired["state"]))
                        self.assertEqual(row["usage"], self.case.pair_row(repaired, current)["usage"])
                        usage = dict(row["usage"])
                        lines = usage.pop("copy")
                        self.assertEqual(expected.setdefault((limit, extra), usage), usage)
                        self.assertEqual((used, 4, 4, not extra), tuple(
                            usage[k] for k in ("data_bytes", "data_slots", "recent_messages", "warning")))
                        line = installed.USAGE.format(label="reused", used="0.0", limit="0.0" if limit == "bytes" else "1.5",
                                                      records=4, record_limit=budget.slots)
                        warning = installed.USAGE_WARNING.format(label="reused", pct=80)
                        detail = "reused history is 80% full." if stopped else warning
                        with self.subTest(surface="doctor"):
                            self.assertEqual([] if extra else [detail], [f["detail"] for f in findings])
                        fact = "This history is 80% full." if stopped else warning
                        forecast = [] if stopped else [installed.USAGE_DAYS_LEFT.format(days=usage["days_left"])]
                        self.assertEqual([line] + ([] if extra else [fact]) + forecast, lines)

        check(pair, "enabled")
        execute = CrossJournal._execute_closeout_step

        def interrupt(journal, capability, record):
            result = execute(journal, capability, record)
            self.assertEqual(("disable_started", "committed"), (record["phase"], result.status))
            raise OSError("interrupted after stop publication")

        with mock.patch.object(CrossJournal, "_execute_closeout_step", interrupt):
            self.assertEqual(35, self.cli("disable")[0])
        check(pair, "stopped")
        archive = self.case.directory / "archive"
        code, result = self.cli("prune", "--pair-id", pair, "--archive", str(archive))
        self.assertEqual((0, "unchanged", False), (code, result["state"], archive.exists()))
        with mock.patch.object(cross_installed, "tcp_listeners_absent", return_value=True),\
                mock.patch.object(cross_optin, "confirm", return_value=True):
            self.assertEqual(0, self.cli("disable")[0])
            self.assertEqual(0, self.cli("enable")[0])
        check(self.charged("2"), "reenabled")

    def test_pending_usage_withholds_label_and_advice(self):
        from floati import cross_reserve, doctor
        from floati.cross_keystore import FixtureStore

        pair = self.charged("3")
        missing = FixtureStore()
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", cross_reserve.Budget(1_500_000, 5)),\
                self.case.backend(self.root, missing):
            code, status = self.case.run_cli(self.root, "status")
            self.assertEqual([], doctor.project_cross_history_findings(self.root, datetime.now(timezone.utc)))
        row = self.case.pair_row(status, pair)
        self.assertEqual((35, "pending", None, None), (code, row["state"], row["label"], row["role"]))
        self.assertTrue(row["usage"]["warning"])
        self.assertTrue(row["usage"]["copy"] == [
            f"{pair}: 0.0 of 1.5 MB and 4 of 5 records used.", "This history is 80% full."])

    def test_legacy_usage_is_measured_without_a_prune(self):
        from floati import cross_reserve, doctor
        from floati.cross_authority import Capability
        from tests import test_cross_journal as legacy

        # Only the historical codec fixture writes v0. Restart with the ordinary installed reader.
        writer = legacy.CrossJournal.for_root(
            self.root, provenance=self.store, anchor_store=self.store.anchor, quota_store=self.store.quota,
            enable_inventory=self.inventory, enable_approval=lambda *_: False, authorize_local_send=lambda *_: True)
        pair, ceremony = "3" * 32, "4" * 32
        for record in (legacy._opened(ceremony), legacy._activation(pair, ceremony)):
            self.assertEqual("committed", legacy._write(writer, "A", record).status)
        result = writer.allocate_outbound(Capability("L", pair, verb="send"), "1", peer_tests._request(pair),
                                          "2020-01-01T00:00:00.000Z")
        self.assertEqual("committed", result.status)
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", cross_reserve.Budget(1_500_000, 1)),\
                self.case.backend(self.root, self.store):
            code, status = self.case.run_cli(self.root, "status")
            self.assertEqual([], doctor.project_cross_history_findings(self.root, datetime.now(timezone.utc)))
        row = self.case.pair_row(status, pair)
        self.assertEqual((0, "legacy_fenced", None), (code, row["state"], row["usage"]["days_left"]))
        self.assertTrue(row["usage"]["warning"])
        self.assertEqual(["This history is 100% full."], row["usage"]["copy"][1:])


class PruneRemedyHomesTests(unittest.TestCase):
    def test_each_journal_remedy_and_its_copy_row_are_byte_equal(self):
        """The journal does not import the copy module, so the two homes are held equal here."""
        from floati import cross_journal
        from floati import cross_pair_installed as installed

        for name in ("PRUNE_ARCHIVE_EXISTS_REMEDY", "PRUNE_ARCHIVE_INVALID_REMEDY", "PRUNE_PAIR_UNKNOWN_REMEDY"):
            with self.subTest(name=name):
                self.assertEqual(getattr(cross_journal, name).encode("utf-8"),
                                 getattr(installed, name).encode("utf-8"))


class DoctorHistoryWiringTests(unittest.TestCase):
    """The doctor run carries each cross history finding, and a warning there leaves its exit code alone."""

    def setUp(self):
        from tests import test_doctor

        self.contract = test_doctor.DoctorContractTests("test_workspace_layout_findings_are_wired_and_read_only")
        self.contract.setUp()
        self.addCleanup(self.contract.doCleanups)

    def test_doctor_carries_the_cross_history_warning(self):
        plain, plain_rc = self.contract.doctor(no_sandbox=True).artifact()
        finding = {"code": "cross_history_filling", "severity": "warning", "subject": "pair",
                   "detail": "History with peer is 80% full.", "remediation": None}
        with mock.patch("floati.doctor.project_cross_history_findings", return_value=[finding]) as projected:
            artifact, rc = self.contract.doctor(no_sandbox=True).artifact()
        projected.assert_called_once()
        self.assertEqual(1, sum(row["code"] == "cross_history_filling" for row in artifact["findings"]))
        self.assertEqual(0, sum(row["code"] == "cross_history_filling" for row in plain["findings"]))
        self.assertEqual(plain_rc, rc)


if __name__ == "__main__":
    unittest.main()
