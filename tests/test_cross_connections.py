"""R12 Am5.17: connections have their own room, so no number of them stops a pair. And no condition at all stops a prune for good.

`RandomTests` runs both sides at random and then takes the way out. Its seed is in every failure.
FLOATI_CROSS_RANDOM="FIRST-LAST" runs those seeds with 100 steps each instead, half of them at the shipped sizes.
"""
from contextlib import contextmanager, nullcontext
import os
from pathlib import Path
import pickle
import random
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic, sleep
from unittest import TestCase, mock

from floati import cross_pair_installed as installed
from floati import cross_address, cross_inbox, cross_reserve
from floati.cross_authority import Capability
from floati.cross_reserve import Budget, open_numbers, project, spent_connections
from floati.errors import ProtocolRefusal
from floati.quiet_window import NativeHost
from tests import cross_journal_harness as harness
from tests.test_cross_journal import CrossJournal
from tests import test_cross_peer as peers
from tests import test_cross_showings as showings
from tests import test_cross_withdraw as withdraw


P, Q = showings.P, showings.Q
KIB = 1024


def load_tests(loader, tests, pattern):
    """Only this module's own tests: the harnesses are test cases too."""
    import unittest

    suite = unittest.TestSuite()
    for case in (RewriteTests, OpenMessageTests, RandomTests):
        own = [name for name in loader.getTestCaseNames(case) if name in vars(case)]
        suite.addTests(case(name) for name in own)
    return suite


@contextmanager
def small_room(rows=24, newest=2):
    """The same rule with a room that is full all the time."""
    with mock.patch.object(cross_reserve, "CONNECTION_BUDGET", Budget(KIB * KIB, rows)),\
            mock.patch.object(cross_reserve, "_NEWEST", newest), mock.patch.object(cross_reserve, "_NEWEST_PROOFS", newest):
        yield


class RewriteTests(showings.ShowingCase):
    def write(self, writer, verb, row, *, journal=None):
        journal = journal or self.journal
        with journal._lock(exclusive=True):
            result = journal._append_locked(Capability(writer, row.get("pair_id"), verb), dict(
                {"schema_version": 1, "enable_id": showings.ENABLE_ONE, "enable_generation": 1}, **row))[0]
        self.assertEqual("committed", result.status)
        return row["id"]

    def attempt(self, number, pair=P, **fields):
        return self.write("L", "send", dict({"kind": "remote_attempt", "id": f"attempt-{pair[0]}-{number}", "pair_id": pair,
                                             "direction": "T-to-S", "delivery_seq": number}, **fields))

    def refused_session(self, number, code, pair=P):
        return self.write("I", "admission", {"kind": "remote_session_refused", "id": f"refused-{code}-{pair[0]}-{number}",
                                             "pair_id": pair, "direction": "S-to-T", "code": code})

    def endpoint(self, name, pid, token):
        row = {"schema_version": 0, "kind": "remote_endpoint_registered", "id": f"cross-endpoint-{name}", "pid": pid,
               "start_token": token}
        return self.write("I", "endpoint_start", row)

    def rewrite(self, journal=None):
        journal = journal or self.journal
        with journal._lock(exclusive=True):
            loaded = journal._load()
            return journal._with_room_for_a_connection(loaded) != loaded

    def kinds(self, *kinds):
        return [row["id"] for row in self.journal.read_committed().records if row["kind"] in kinds]

    def test_what_goes_and_what_stays(self):
        self.deliver(3)
        self.read()
        messages = [row for row in self.journal.read_committed().records if row["kind"].startswith("remote_")]
        block = self.refused_session(1, "cross_delivery_history_lost", pair=Q)
        proofs = [self.refused_session(number, "cross_pin_mismatch") for number in range(1, 5)]
        attempts = [self.attempt(number) for number in range(1, 41)]
        with small_room():
            self.assertTrue(self.rewrite())
            self.assertEqual(attempts[-2:], self.kinds("remote_attempt"))
            self.assertEqual([block, *proofs[-2:]], self.kinds("remote_session_refused"))
            after = [dict(row, seq=None, prev=None) for row in self.journal.read_committed().records]
            for row in messages:
                self.assertIn(dict(row, seq=None, prev=None), after)
            self.assertFalse(self.rewrite(), "it rewrote with nothing to drop")
            for number in range(100, 200):  # The row that blocks a pair stays through any number of them.
                self.attempt(number)
                self.rewrite()
            self.assertIn(block, self.kinds("remote_session_refused"))
            self.assertLess(len(self.kinds("remote_attempt")), 13)

    def test_an_endpoint_goes_only_when_its_process_is_proven_gone(self):
        here = NativeHost().identity(os.getpid())
        ended = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        gone = NativeHost().identity(ended.pid)
        self.addCleanup(ended.stdin.close)
        rows = [{"schema_version": 1, "seq": number, "id": name, "kind": "remote_endpoint_registered", "pid": pid, "start_token": token}
                for number, (name, pid, token) in enumerate((
                    ("this process", os.getpid(), here), ("one that runs", ended.pid, gone),
                    ("this number, before this process had it", os.getpid(), gone.replace(str(ended.pid), str(os.getpid()), 1)),
                    ("no identity that anyone can check", 4, "starting")), 1)]
        from floati.cross_installed import observe_stdio

        living = lambda: [row["seq"] for row in rows if observe_stdio(row) != "inert"]
        self.assertEqual([1, 2, 4], living())
        self.assertEqual({"this number, before this process had it"}, spent_connections(rows, living()))
        ended.communicate()
        self.assertEqual([1, 4], living())
        self.assertEqual({row["id"] for row in rows} - {"this process", "no identity that anyone can check"},
                         spent_connections(rows, living()))

    def test_the_living_endpoints_are_named_in_the_reason(self):
        for number in range(20):
            self.attempt(number)
        unknown = self.endpoint("starting", 4, "starting")
        with small_room():
            self.assertTrue(self.rewrite())
        self.assertEqual([unknown], self.kinds("remote_endpoint_registered"))
        link, = [row for row in self.journal.read_committed().records if row["kind"] == "cross_journal_link"]
        self.assertRegex(link["reason"], r"\Aspent-connections:[0-9]+\Z")
        self.assertRaises(ProtocolRefusal, self.journal.compact, "L", link["reason"])

    def test_more_than_64_unknown_endpoints_all_stay_and_hold_up_nobody_else(self):
        attempts = [self.attempt(number) for number in range(80)]
        unknown = [self.endpoint(f"starting-{number}", 4, "starting") for number in range(65)]
        with mock.patch.object(cross_reserve, "CONNECTION_BUDGET", Budget(KIB * KIB, 160)):
            self.assertTrue(self.rewrite())
            self.assertEqual(unknown, self.kinds("remote_endpoint_registered"))
            self.assertEqual(attempts[-64:], self.kinds("remote_attempt"))
            link, = [row for row in self.journal.read_committed().records if row["kind"] == "cross_journal_link"]
            self.assertEqual("spent-connections:all", link["reason"])
            rewrites = 0
            for number in range(100, 200):  # Half the room stays used, and still not every connection rewrites.
                self.attempt(number)
                rewrites += self.rewrite()
            self.assertTrue(1 <= rewrites <= 12, rewrites)
            self.assertEqual(unknown, self.kinds("remote_endpoint_registered"))

    def test_a_cut_at_any_step_leaves_the_old_journal_or_the_new_one(self):
        self.deliver(2)
        for number in range(1, 16):
            self.attempt(number)
        start = harness.snapshot(self.directory)
        old, seen = self.kinds("remote_attempt"), set()
        with small_room(), TemporaryDirectory() as other:
            for step in range(200):
                directory = Path(other) / f"cut-{step}" / "cross"
                harness.materialize(start, directory)
                storage = harness.TracingStorage(directory, stop_at=step, stop="raise")
                try:
                    self.rewrite(CrossJournal(directory, storage=storage))
                    finished = True
                except harness.SimulatedCrash:
                    finished = False
                again = CrossJournal(directory, storage=harness.TracingStorage(directory))
                again.maintain()  # The next local command finishes what was begun.
                left = [row["id"] for row in again.read_committed().records if row["kind"] == "remote_attempt"]
                self.assertIn(left, (old, old[-2:]), step)
                self.assertEqual(2, sum(row["kind"] == "remote_inbound" for row in again.read_committed().records))
                seen.add(len(left))
                if finished:
                    break
        self.assertTrue(finished)
        self.assertEqual({len(old), 2}, seen)
        self.assertGreater(step, 8)

    def test_connections_cost_their_pair_nothing_and_a_full_room_ends_only_a_stream(self):
        before = project(self.journal.read_committed().records)
        for number in range(5):
            self.attempt(number)
        state = project(self.journal.read_committed().records)
        self.assertEqual((before.pair_data, before.data_bytes, before.data_slots), (state.pair_data, state.data_bytes, state.data_slots))
        self.assertEqual(5, state.connections.slots)
        with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", Budget(0, 0)):
            self.attempt(6)
            with mock.patch.object(cross_reserve, "CONNECTION_BUDGET", Budget(KIB * KIB, 6)), self.assertRaises(ProtocolRefusal) as full:
                self.attempt(7)
        self.assertEqual("cross_stream_interrupted", full.exception.code)
        self.assertEqual((KIB * KIB, 1024), (cross_reserve.CONNECTION_BUDGET.bytes, cross_reserve.CONNECTION_BUDGET.slots))
        self.assertEqual((56 * KIB * KIB, 90000), (cross_reserve.CONNECTION_BUDGET.bytes + cross_reserve.DATA_BUDGET.bytes,
                                                   cross_reserve.CONNECTION_BUDGET.slots + cross_reserve.DATA_BUDGET.slots))

    def test_showing_again_never_takes_the_room_that_settling_needs(self):
        self.deliver(3)
        self.read()
        state = project(self.journal.read_committed().records)
        used, held = state.pair_data[P], sum(len(item.remaining) for item in state.deliveries.values() if item.pair_id == P)
        for more, shown in ((2048 + 4096, True), (2048 + 4095, False)):
            limit = Budget(used.bytes + held * 2048 + more, 5625)
            with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", limit):
                self.assertEqual("completion" if shown else "completion_deferred", cross_reserve.admit(
                    state, {"kind": "remote_presented", "pair_id": P}, 600, delivery=next(iter(state.deliveries.values())),
                    replacement=True))

    def test_only_the_highest_frontier_is_kept_and_an_ended_pair_holds_no_room(self):
        for number in range(1, 5):
            self.write("I", "reconcile", {"kind": "remote_reconcile_frontier", "id": f"frontier-{number}", "pair_id": P,
                                          "direction": "T-to-S", "frontier": number, "checkpoint_digest": "a" * 64})
        with mock.patch("floati.cross_journal.admit_compaction", lambda *_, **__: None):
            self.journal.compact("L")
        self.assertEqual(["frontier-4"], self.kinds("remote_reconcile_frontier"))
        self.deliver(1, start=5)
        self.deliver(1, start=3, pair=Q)
        records = list(self.journal.read_committed().records)
        self.assertEqual((4, 2, 6), tuple(open_numbers(project(records), pair) for pair in (P, Q, None)))
        records.append({"kind": "cross_pair_revoked", "id": "end", "pair_id": P, "cause": "local", "schema_version": 1})
        self.assertEqual((0, 2, 2), tuple(open_numbers(project(records), pair) for pair in (P, Q, None)))


class _SharedAnchor:
    """The fixture's key store in a file: a rewrite in a receiver's process moves the anchor for every later process."""

    before_advance = None

    def __init__(self, path, value):
        self.path = Path(path)
        self.path.write_bytes(pickle.dumps(value))

    value = property(lambda self: self.read())

    def read(self):
        return pickle.loads(self.path.read_bytes())

    def compare_and_set(self, expected, successor):
        if self.read() != expected:
            return False
        self.path.write_bytes(pickle.dumps(successor))
        return True


class ConnectionCase(withdraw.WithdrawCase):
    def _roots(self, **options):
        roots = super()._roots(**options)
        for side in roots[:2]:
            side.anchor = _SharedAnchor(self.base / f"{next(self.files)}.anchor", side.anchor.value)
        return roots


class OpenMessageTests(ConnectionCase):
    def said(self, status):
        return status.outcome, status.code, cross_address.render(status, label="desk", node="peer", pair="p", root=self.root_folder, verb="send")

    def rows_after_rewrites(self, roots, times=30):
        """Failed dials for another message, until the sender's journal was rewritten several times."""
        generations = set()
        for _ in range(times):
            self.lost_send(roots, "noise")
            generations.add(self._peer(roots[1]).journal.read_committed().journal_id)
        self.assertGreater(len(generations), 3)

    def test_a_rewrite_changes_nothing_that_anyone_is_told_about_an_open_message(self):
        roots, caller = self.pair(sends=0)
        receiver, sender, pair = roots
        never = self.lost_send(roots, "never")
        request = peers._request(pair, note="n arrived")
        self._send(roots, caller, "arrived", request, cut="receipt")
        arrived, = [row["id"] for row in self.rows_of(sender, "remote_outbound") if row["idempotency_key"] == "arrived"]
        before = {name: self.said(self._peer(sender).receipt(name)) for name in (never, arrived)}
        with small_room():
            self.rows_after_rewrites(roots)
            self.assertFalse([row for row in self.rows_of(sender, "remote_attempt") if row["outbound_id"] == arrived])
            self.assertEqual(before, {name: self.said(self._peer(sender).receipt(name)) for name in (never, arrived)})
            for outcome, code, words in before.values():
                self.assertEqual("UNKNOWN", outcome)
                self.assertNotIn("Nothing was sent", " ".join(filter(None, words)))
            offline = self._peer(sender, ssh_runtime=withdraw._Unreachable()).send(
                caller, "arrived", request, deadline=monotonic() + 10, timestamp=peers._STAMP)
            self.assertEqual("UNKNOWN", offline.outcome)
            self._send(roots, caller, "arrived", request)
            self.assertEqual(1, sum(row["delivery_seq"] == 2 for row in self.rows_of(receiver, "remote_inbound")), "it arrived twice")

    def test_an_old_opening_proof_is_refused_after_its_row_is_gone(self):
        roots, caller = self.pair(sends=1)
        receiver, _, pair = roots
        old, = self.rows_of(receiver, "remote_session_opened")
        proof = {key: value for key, value in old.items() if key not in ("seq", "prev")}
        with small_room():
            for number in range(2, 16):
                self._send(roots, caller, str(number), peers._request(pair, note=f"n {number}"))
        self.assertNotIn(old["id"], [row["id"] for row in self.rows_of(receiver, "remote_session_opened")])
        journal = self._peer(receiver).journal
        journal._authenticate_open = lambda *_: True  # Even if a transport vouched for it.
        newest = self.rows_of(receiver, "remote_session_opened")[-1]
        for replayed in (proof, {key: value for key, value in newest.items() if key not in ("seq", "prev")}):
            before = self._rows(receiver)
            with self.assertRaises(ProtocolRefusal) as refused:
                journal.open_authenticated(replayed, object())
            self.assertEqual("cross_stream_owner_invalid", refused.exception.code)
            self.assertEqual(before, self._rows(receiver))

    def at_the_message_limit(self, backend, pair):
        state = project(self._rows(backend))
        used, held = state.pair_data[pair], sum(len(item.remaining) for item in state.deliveries.values() if item.reserved)
        return Budget(used.bytes + held * 2048 + (64 + 4 * open_numbers(state, pair)) * KIB + 200, 5625)

    def test_no_number_of_connections_closes_a_full_pair(self):
        """The independent review's P1, its three cases in short: refused ones, failed dials, and the way out after them."""
        roots, caller = self.pair(sends=0)
        receiver, sender, pair = roots
        self.lost_send(roots, "1")
        self._send(roots, caller, "2", peers._request(pair, note="n 2"))
        limit = min((self.at_the_message_limit(side, pair) for side in (receiver, sender)), key=lambda budget: budget.bytes)
        with small_room(rows=16), mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", limit):
            for number in range(12):
                self._send(roots, caller, "1", peers._request(pair, note="n 1"), cut="envelope")
                self._peer(sender, ssh_runtime=withdraw._Unreachable()).send(
                    caller, "2", peers._request(pair, note="n 2"), deadline=monotonic() + 10, timestamp=peers._STAMP)
            for side in (receiver, sender):
                self.assertLess(project(self._rows(side)).connections.slots, 17)
                self.assertGreater(int(self._peer(side).journal.read_committed().journal_id.rsplit("-g", 1)[1]), 2)
            self.assertEqual(1, self.run_prune(roots, "sender", withdraw=True)[1]["open"]["withdrawn"])
            self.assertEqual(2, self.run_prune(roots, "receiver")[1]["received"]["retired"])

    def test_endpoints_that_never_got_a_connection_do_not_fill_the_room(self):
        """An SSH client that starts the program and then fails leaves one endpoint row, and no opening."""
        import multiprocessing

        roots, caller = self.pair(sends=1)
        context = multiprocessing.get_context("fork")
        with small_room(rows=16):
            for _ in range(20):
                child = context.Process(target=lambda: self._peer(roots[0]).start_stdio())
                child.start()
                child.join(20)
                self.assertEqual(0, child.exitcode)
            self.assertLess(len(self.rows_of(roots[0], "remote_endpoint_registered")), 16)
            self.assertEqual("refused_remote", self._send(roots, caller, "2", peers._request(roots[2], note="n 2"))[0].outcome)

    def test_an_endpoint_that_nobody_can_identify_stops_only_the_next_ssh_endpoint(self):
        roots, caller = self.pair(sends=1)
        receiver, _, pair = roots
        peer = self._peer(receiver)
        verify, own = peer.journal._verify_endpoint, os.getpid()
        peer.journal._verify_endpoint = lambda row, owner: verify(row, owner) if row["pid"] == own else "pending"
        before = self._rows(receiver)
        with self.assertRaises(ProtocolRefusal) as refused:
            peer.start_stdio()
        self.assertEqual("cross_endpoints_unproven", refused.exception.code)
        self.assertEqual("Floati cannot tell whether earlier SSH connections to this folder have ended, so it starts no new one. "
                         "Direct connections still work.", refused.exception.detail)
        self.assertEqual("Restart this machine. That ends them for certain.", refused.exception.remedy)
        self.assertEqual(before, self._rows(receiver))
        self.assertEqual("refused_remote", self._send(roots, caller, "2", peers._request(pair, note="n 2"))[0].outcome)

    def test_the_dialler_reads_why_the_other_machine_starts_no_endpoint(self):
        """The other machine's program can only leave a code on stderr. SSH brings it here, and here it becomes words."""
        from types import SimpleNamespace
        from floati import cross_ssh

        roots, caller = self.pair(sends=1)
        _, sender, pair = roots
        program = self.folder()[1] / "ssh"
        runtime = SimpleNamespace(open=lambda target, *, bootstrap: cross_ssh.SshProcess(
            cross_ssh.SshTarget("builder", "desk.example", 22, "/opt/floati"), bootstrap=bootstrap))
        said = {"cross_endpoints_unproven": (
            "Floati cannot tell whether desk received this message. desk cannot tell whether earlier SSH connections to it have ended, "
            "so it starts no new one.", "Restart that machine. That ends them for certain. Then run the same command again. It uses the "
            "same retry key, so the message is never sent twice."),
                "cross_disabled": (
            "Floati cannot tell whether desk received this message. Floati could not reach desk: the SSH connection failed.",
            "Run the same command again once it can be reached. It uses the same retry key, so the message is never sent twice. "
            f"If it keeps failing, run floati cross status --root ROOT on the other machine. If it still lists this pair as published, keep it and check the network. If not, end it here with floati cross unpair --root /fleet --pair-id {pair} and pair again.")}
        for number, (code, words) in enumerate(said.items(), 2):
            with self.subTest(code=code):
                program.write_text(f"#!{sys.executable}\nimport os\nos.write(2, b'a notice\\n{code}\\n')\nraise SystemExit(2)\n")
                program.chmod(0o700)
                with mock.patch.object(cross_ssh, "_SSH_EXECUTABLE", str(program)):
                    status = self._peer(sender, ssh_runtime=runtime).send(
                        Capability("L", pair, verb="send"), str(number), peers._request(pair, note=f"n {number}"),
                        deadline=monotonic() + 20)
                self.assertEqual(("UNKNOWN", "cross_transport_ssh_failed"), (status.outcome, status.code))
                self.assertEqual(("degraded", *words), cross_address.render(
                    status, label="desk", node="n", pair=pair, root=SimpleNamespace(path="/fleet"), verb="send", detail=status.detail))
                outcome = [row for row in self._rows(sender) if row["kind"] == "remote_transport_attempt"][-1]
                self.assertEqual({"class": "other", "exit_status": 2, "signal": None}, outcome["diagnostic"])

    def test_a_run_that_made_no_connection_says_so(self):
        roots, caller = self.pair(sends=1)
        _, sender, pair = roots
        request = peers._request(pair, note="n 1")
        connected, _ = self._send(roots, caller, "1", request)
        self.assertIsNone(connected.unreached)
        offline = self._peer(sender, ssh_runtime=withdraw._Unreachable()).send(
            caller, "1", request, deadline=monotonic() + 10, timestamp=peers._STAMP)
        self.assertEqual(("refused_remote", "cross_transport_unreachable"), (offline.outcome, offline.unreached))
        for unreached, words in (
                ("cross_transport_unreachable", "Delivered earlier. Receipt r. Floati could not reach desk now: nothing answered at its address."),
                ("cross_storage_low", "Delivered earlier. Receipt r. Floati could not reach desk now: the connection could not be made."),
                ("none", "Delivered earlier. Receipt r. This run made no connection."), (None, "Delivered to peer on desk. Receipt r.")):
            status = cross_address_status(unreached)
            self.assertEqual(words, cross_address.render(status, label="desk", node="peer", pair="p", root=self.root_folder, verb="send")[1])


def cross_address_status(unreached):
    from floati.cross_session import ReceiptStatus

    return ReceiptStatus("delivered_remote", "record", "r", unreached=unreached)


class RandomTests(ConnectionCase):
    """Both sides at random, at small and at shipped sizes. Whatever happened, the way out must always work."""

    def test_a_seeded_burst_fills_the_receiver_then_settles_across_pages(self):
        """Keep the random walk intact. Give its operations a second start at a known boundary."""
        from floati import cross_peer, cross_session

        self.dice = random.Random(7)
        self.roots = self._roots(allow=("peer",))
        self.receiver, self.sender, self.pair_id = self.roots
        self.keys, self.count, self.retired = [], 0, False
        serve = self.serving
        initial = project(self._rows(self.receiver)).pair_data[self.pair_id]

        def limited(inside):
            # Only the forked receiver has a small budget. Three refusals beside the missing first number fit.
            cross_reserve.PAIR_DATA_BUDGET = Budget(3670016, initial.slots + 64 + 5 + 3 * 2)
            return serve(inside)

        with mock.patch.object(self, "serving", limited), mock.patch.object(cross_peer, "_PAGE_SIZE", 4),\
                mock.patch.object(cross_session, "_PAGE_SIZE", 4):
            self.failed()
            self.assertEqual(1, len(self.open_of(self.sender)))
            for _ in range(4):
                self.count += 1
                key = self.count, self.dice.choice(("ask_question", "message")), "nobody"
                status = self.send(key)
                self.keys.append(key)
                expected = ("refused_remote", "cross_node_not_allowed") if self.count <= 4 else (
                    "transient_refused", "cross_storage_cap")
                self.assertEqual(expected, (status.outcome, status.code))
            stored = self.of(self.receiver, "remote_inbound")
            self.assertEqual([2, 3, 4], [row["delivery_seq"] for row in stored])
            self.assertTrue(all(cross_reserve.inbound_result(row) == "refused" for row in stored))
            self.assertEqual(1, open_numbers(project(self._rows(self.receiver))))
            settled = self.pruning(self.sender, withdrawing=True)
            self.assertEqual((2, 0), (settled["open"]["withdrawn"], settled["open"]["still_open"]))
            self.assertEqual(5, self.pruning(self.receiver)["received"]["retired"])
            self.send(self.keys[1])  # A repeat carries the receiver's frontier back on the last page.
            pages = self.of(self.receiver, "remote_reconcile_progress")
            self.assertEqual([(0, False), (1, True)], [(row["page"], row["last"]) for row in pages])
            self.assertEqual(5, self.pruning(self.sender)["sent"]["retired"])
            for side in (self.receiver, self.sender):
                self.assertEqual(0, open_numbers(project(self._rows(side))))
            self.new_after_the_way_out()

    def test_after_any_history_everything_can_be_settled_pruned_and_a_new_message_fits(self):
        asked = os.environ.get("FLOATI_CROSS_RANDOM")
        if asked:
            first, last = map(int, asked.split("-"))
            for seed in range(first, last + 1):
                self.run_seed(seed, steps=100, shipped=seed % 2 == 0)
        else:
            self.run_seed(7, steps=0, shipped=False)

    def run_seed(self, seed, *, steps, shipped):
        self.dice, self.history = random.Random(seed), []
        try:
            # Few rows or few bytes, so that the exact limit of either is met again and again.
            pair = Budget(3670016, 5625) if shipped else self.dice.choice((Budget(110 * KIB, 5625), Budget(3670016, 112)))
            with mock.patch.object(cross_reserve, "PAIR_DATA_BUDGET", pair), nullcontext() if shipped else small_room(rows=20):
                self.walk(steps)
        except BaseException as failure:
            raise AssertionError(f"FLOATI_CROSS_RANDOM={seed}-{seed} after {self.history}") from failure

    # One side sends by dialling. The other one can only use a connection that the first one holds, as in the product.
    def walk(self, steps):
        self.roots = self._roots(allow=("peer", "gone"))
        self.receiver, self.sender, self.pair_id = self.roots
        self.keys, self.count, self.retired, self.questions = [], 0, False, []
        acts = [self.new] * 6 + [self.again] * 3 + [self.failed] * 3 + [self.cut] * 3 + [self.visit] * 3 + [
            self.read_some] * 2 + [self.ack_some] * 3 + [self.reject] + [self.answer] * 2 + [self.prune_one] * 2 + [
            self.withdraw_one_side] + [self.retire]
        # The suite's short run does everything at least once, in a random order, and then takes the way out once.
        once = [self.new] * 3 + [act for number, act in enumerate(acts) if act not in acts[:number]]
        self.dice.shuffle(once)
        for step, act in enumerate([self.dice.choice(acts) for _ in range(steps)] or [self.new, self.new, *once]):
            self.history.append(act.__name__)
            act()
            if steps and step % 9 == 8:
                self.history.append("WAY OUT")
                self.way_out()
        self.history.append("WAY OUT")
        self.way_out()

    def peer(self, side, **services):
        peer = self._peer(side, **services)
        peer.journal._hold_source = lambda row: nullcontext(self.decisions.get(row["decision_id"]))
        peer.journal._retirement_source = lambda node, act: act(self.gone if self.retired and node == "gone" else None)
        return peer

    decisions, gone = {}, {"id": "registry-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f", "kind": "registry_entry", "node_id": "gone",
                           "state": "retired"}

    def request(self, key):
        number, kind, node = key
        verb = "ask" if kind == "ask_question" else "send"
        body = peers._request(self.pair_id, note=f"n {number} " * 40, recipient=node)
        body["verb"], body["envelope_fields"]["kind"] = verb, kind
        return body

    def send(self, key, *, runtime=None, cut=None, hold=0.0, inside=None):
        """One command of the dialling side. `inside`: what the other side's own commands do on that connection."""
        endpoints = peers._ForkedEndpoints(lambda: self.serving(inside))
        body = self.request(key)
        with self._cut(cut):
            try:
                return self.peer(self.sender, ssh_runtime=runtime or endpoints).send(
                    Capability("L", self.pair_id, verb=body["verb"]), f"k{key[0]}", body, deadline=monotonic() + 10,
                    timestamp=peers._STAMP, hold_for_answer=monotonic() + hold if hold else None)
            except ProtocolRefusal as refusal:
                self.assertIn(refusal.code, ("cross_storage_cap", "cross_open_sends_full"))
                return refusal
            finally:
                endpoints.collect()

    def serving(self, inside):
        """The receiver's fresh process. Its listener's owner also runs `inside(peer, submit)` once a stream is there."""
        from floati.cross_session import StreamOwners, own_stream

        peer = self.peer(self.receiver)
        if inside is not None:
            def serve(session):
                owners = StreamOwners(1.0)
                submit = lambda verb, record: owners.submit(
                    Capability("L", self.pair_id, verb=verb), record, "local", deadline=monotonic() + 3)
                helper = threading.Thread(target=inside, args=(peer, submit), daemon=True)
                helper.start()
                try:
                    return own_stream(session, owners)
                finally:
                    helper.join(5)
            peer.serve_ingress = serve
        return peer

    def new(self):
        self.count += 1
        node = self.dice.choice(("peer", "peer", "peer", "nobody", "gone"))
        key = (self.count, self.dice.choice(("message", "message", "ask_question")), node)
        if not isinstance(self.send(key), ProtocolRefusal):
            self.keys.append(key)

    def again(self):
        if self.keys:
            self.send(self.dice.choice(self.keys))

    def failed(self):
        self.count += 1
        key = (self.count, "message", "peer") if self.dice.random() < 0.6 or not self.keys else self.dice.choice(self.keys)
        if not isinstance(self.send(key, runtime=withdraw._Unreachable()), ProtocolRefusal) and key not in self.keys:
            self.keys.append(key)

    def cut(self):
        self.count += 1
        key = (self.count, "message", "peer") if self.dice.random() < 0.5 or not self.keys else self.dice.choice(self.keys)
        if not isinstance(self.send(key, cut=self.dice.choice(("hello", "reconcile", "envelope", "receipt", "receipt_ack"))), ProtocolRefusal) and key not in self.keys:
            self.keys.append(key)

    def of(self, side, *kinds):
        return [row for row in self._peer(side).journal.read_committed(require_settled=True).records if row["kind"] in kinds]

    def open_of(self, side):
        peer = self._peer(side)
        return installed._open_sends(peer.journal.read_committed().records, self.pair_id, "S-to-T" if side is self.receiver else "T-to-S")[0]

    def unfinished(self, side):
        return cross_inbox.unfinished(self._peer(side).journal.read_committed().records)

    def tokens(self, side, node, again=False):
        journal = self.peer(side).journal
        with mock.patch("floati.inbound_hold.withhold_unapproved", lambda root, node, messages: list(messages)):
            try:
                return cross_inbox.show(journal, node, "sess-a", root=self.root_folder, again=again)[1]
            except ProtocolRefusal as refusal:
                self.assertIn(refusal.code, ("cross_completion_deferred", "cross_storage_cap"))
                return []

    def read_some(self):
        self.tokens(self.receiver, "peer", again=self.dice.random() < 0.7)

    def acknowledge(self, side, node, share):
        for line in self.tokens(side, node, again=True):
            if self.dice.random() < share:
                result = cross_inbox.ack(self.peer(side).journal, node, "sess-a", line["id"], bytes.fromhex(line["token"]))
                self.assertEqual("committed", result.status)

    def ack_some(self):
        self.acknowledge(self.receiver, "peer", 0.6)

    def reject(self):
        waiting = [row for row in self.unfinished(self.receiver) if row["recipient"] == "peer"]
        if waiting:
            row, number = self.dice.choice(waiting), len(self.decisions)
            decision = {"id": f"inbound-hold-0190f0e1a2b37c4d8e9f0a1b2c3d{number:04x}", "phase": "rejected", "node_id": "peer",
                        "message_id": row["local_message_id"], "hold_id": "inbound-hold-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f",
                        "envelope_digest": row["hold_digest"]}
            RandomTests.decisions = dict(self.decisions, **{decision["id"]: decision})
            result = self.peer(self.receiver).journal.append(
                Capability("M", self.pair_id, verb="hold_accounting"), cross_inbox.rejection_body(row, decision))
            self.assertEqual("committed", result.status)

    def answer(self):
        """The receiver's own message: allocated now, delivered only when the other side visits."""
        asked = [row for row in self.of(self.receiver, "remote_inbound") if row.get("envelope", {}).get("kind") == "ask_question"]
        if asked:
            self.count += 1
            fields = dict(peers._request(self.pair_id, note=f"n {self.count}")["envelope_fields"], kind="ask_answer",
                          direction="S-to-T", recipient_node="local", reply_to=self.dice.choice(asked)["envelope_id"])
            try:
                self.peer(self.receiver).journal.allocate_outbound(
                    Capability("L", self.pair_id, verb="send"), f"a{self.count}", {"verb": "send", "envelope_fields": fields}, peers._STAMP)
            except ProtocolRefusal as refusal:
                self.assertEqual("cross_storage_cap", refusal.code)

    def visiting(self, verb, share=1.0):
        """The dialling side connects and stays a moment. The other side delivers or withdraws what it has open."""
        wanted = [row["id"] for row in self.open_of(self.receiver) if self.dice.random() < share]
        settled = [key for key in self.keys if key[1] == "ask_question"] or self.keys
        if settled:
            self.send(settled[-1], hold=0.25 + 0.1 * len(wanted), inside=lambda peer, submit: [submit(verb, record) for record in wanted])

    def visit(self):
        self.visiting(self.dice.choice(("send", "send", "withdraw")), 0.7)

    def retire(self):
        self.retired = True

    def pruning(self, side, *, withdrawing=False):
        archive = self.base / f"{next(self.files)}.jsonl"
        endpoints = peers._ForkedEndpoints(lambda: self.serving(None))
        peer = self.peer(side, ssh_runtime=endpoints)
        registry = mock.Mock(with_retirement=lambda node, act: act(self.gone if self.retired and node == "gone" else None))
        with mock.patch("floati.registry.Registry", lambda root: registry), mock.patch.object(installed, "_say", lambda line: None),\
                mock.patch.object(installed, "sleep", lambda seconds: None), peer.journal.named_archive(archive) as named:
            try:
                return installed._prune(peer, self.root_folder, self.pair_id, named, archive, withdraw=withdrawing)[1]
            finally:
                endpoints.collect()

    files = iter(range(10 ** 6))

    def prune_one(self):
        self.pruning(self.dice.choice((self.receiver, self.sender)))

    def withdraw_one_side(self):
        self.pruning(self.sender, withdrawing=True)

    def way_out(self):
        """What the texts tell a person to do, and nothing else. Then nothing is open, and a new message arrives."""
        self.retire()
        for _ in range(2):
            with mock.patch("floati.cross_session.charge_ingress", lambda prior, now: [now, 0]):  # The rate only costs time.
                self.pruning(self.sender, withdrawing=True)
                self.visiting("withdraw")
            self.acknowledge(self.receiver, "peer", 1)
            self.acknowledge(self.sender, "local", 1)
            self.pruning(self.receiver)
            if self.keys:
                self.send(self.keys[-1])
            self.pruning(self.sender)
        for side in (self.receiver, self.sender):
            self.assertEqual([], self.open_of(side), "something is still open")
            self.assertEqual(0, open_numbers(project(self._peer(side).journal.read_committed().records)))
        # What the last connections of the way out carried may still be here on each side. Nothing older may.
        for side, kind, name in ((self.receiver, "remote_inbound", "received"), (self.sender, "remote_inbound", "received"),
                                 (self.receiver, "remote_outbound", "sent"), (self.sender, "remote_outbound", "sent")):
            left = [row["delivery_seq"] for row in self.of(side, kind)]
            self.assertLessEqual(len(left), 1, f"a prune stopped at what the {'dialling' if side is self.sender else 'other'} side {name}")
        self.new_after_the_way_out()

    def new_after_the_way_out(self):
        self.count += 1
        key = (self.count, "message", "peer")
        with mock.patch("floati.cross_session.charge_ingress", lambda prior, now: [now, 0]):
            status = self.send(key)
        if isinstance(status, ProtocolRefusal) or status.outcome != "delivered_remote":
            state = [project(self._peer(side).journal.read_committed().records).pair_data.get(self.pair_id) for side in (self.receiver, self.sender)]
            self.fail(f"a new message does not fit after the way out: {status}, {state}")
        self.keys.append(key)
