"""LOCK-1 — a ledger-lock refusal must name WHICH ledger was contended.

`ledger_lock_timeout` used to render `path.name`, so the tenant `events.jsonl`
and `runs/events.jsonl` produced the identical detail

    events.jsonl.lock lock remained contended for 1 second

and a receipt carrying it could not say which of the two was held. The CI
ruling's own Am.1 evidence quoted the wrong one for exactly that reason.

⇒ A REFUSAL THAT CANNOT NAME ITS SUBJECT SENDS THE NEXT READER TO THE WRONG
FILE, and it does it while looking like a complete answer.

The remedy is the ROOT-RELATIVE coordinate — never the absolute host path. A
refusal detail is carried in a receipt and receipts are exported; an absolute
path publishes the host's own coordinates, and the exporter's redactor removes
only the prefixes it enumerates.
"""

from __future__ import annotations

import ast
import fcntl
import pathlib
import tempfile
import time
import unittest
from pathlib import Path

from floati import jsonl
from floati.errors import ProtocolRefusal
from floati.identity_fence import (
    GOVERNED_TEMP_PREFIXES,
    HOME_PREFIX,
)
from floati.jsonl import _lock_beside, _lock_coordinate, append_record
from floati.root import FloatiRoot
from tests.temp_roots import REAL_TEMP_ROOT


TENANT_LEDGER = Path("events.jsonl")
RUN_LEDGER = Path("runs/events.jsonl")
SHIPPED_PACKAGE = pathlib.Path(__file__).parents[1] / "floati"


class LockRefusalCoordinateTests(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(self.temp.cleanup)
        self.root = FloatiRoot.open(Path(self.temp.name) / "fleet", "alpha")

    def record(self, record_id: str) -> dict:
        return {
            "schema_version": 0,
            "id": "registry-018f7e9b3c117abc8def0123456789ab",
            "tenant_id": "alpha",
            "timestamp": "2026-07-31T12:00:00.000Z",
            "kind": "registry_entry",
            "node_id": record_id,
            "role": "worker",
            "state": "active",
        }

    def _hold(self, relative: Path) -> Path:
        """Hold the exclusive lock beside one ledger for the whole test.

        `flock` is bound to the OPEN FILE DESCRIPTION, not to the process, so a
        second independent open in this same process contends exactly as
        another process would. That is what makes this deterministic: no
        thread, no sleep, no race to lose.
        """

        ledger = self.root.resolve_relative(relative)
        lock_path, _coordinate = _lock_beside(ledger, relative)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+b")
        self.addCleanup(handle.close)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lock_path

    def _contended_detail(self, relative: Path) -> str:
        with self.assertRaises(ProtocolRefusal) as caught:
            append_record(
                self.root, relative, self.record("n-1"),
                allowed_kinds={"registry_entry"},
            )
        self.assertEqual("ledger_lock_timeout", caught.exception.code)
        return caught.exception.detail

    def test_the_two_events_ledgers_refuse_with_distinguishable_details(self) -> None:
        """Catches a lock refusal that cannot say which ledger was contended."""
        self._hold(TENANT_LEDGER)
        self._hold(RUN_LEDGER)

        tenant_detail = self._contended_detail(TENANT_LEDGER)
        run_detail = self._contended_detail(RUN_LEDGER)

        self.assertNotEqual(tenant_detail, run_detail)
        self.assertTrue(
            tenant_detail.startswith("events.jsonl.lock "), tenant_detail
        )
        self.assertTrue(
            run_detail.startswith("runs/events.jsonl.lock "), run_detail
        )
        # Both still say what they always said about the contention itself;
        # the coordinate is added, and nothing is taken away.
        for detail in (tenant_detail, run_detail):
            self.assertIn("remained contended for 1 second", detail)

    def test_a_lock_refusal_never_carries_an_absolute_host_path(self) -> None:
        """Catches a receipt-bound refusal publishing the host's coordinates."""
        self._hold(RUN_LEDGER)
        detail = self._contended_detail(RUN_LEDGER)

        self.assertFalse(detail.startswith("/"), detail)
        self.assertNotIn(str(self.temp.name), detail)
        self.assertNotIn(HOME_PREFIX, detail)
        for prefix in GOVERNED_TEMP_PREFIXES:
            self.assertNotIn(prefix, detail)

    def test_the_coordinate_refuses_an_absolute_or_escaping_path(self) -> None:
        """Catches the fence moving from construction to export."""
        for bad in ("/etc/passwd", "../outside/events.jsonl", "", "a/../../b"):
            with self.subTest(candidate=bad):
                with self.assertRaises(ValueError):
                    _lock_coordinate(bad)
        self.assertEqual(
            "runs/events.jsonl", _lock_coordinate(Path("runs/events.jsonl"))
        )
        self.assertEqual("events.jsonl", _lock_coordinate("events.jsonl"))

    def test_lock_and_coordinate_are_derived_from_the_same_pair(self) -> None:
        """Catches the locked file and the printed name drifting apart."""
        ledger = self.root.resolve_relative(RUN_LEDGER)
        lock_path, coordinate = _lock_beside(ledger, RUN_LEDGER)

        self.assertEqual("runs/events.jsonl.lock", coordinate)
        self.assertEqual(ledger.with_name("events.jsonl.lock"), lock_path)
        # The coordinate names the lock RELATIVE TO THE ROOT, so joining it
        # back onto the tenant home must land on the very file that is locked.
        self.assertEqual(lock_path, self.root.resolve_relative(coordinate))

    def test_every_shipped_lock_site_names_its_coordinate(self) -> None:
        """Catches a new `_locked_path` call site reintroducing the ambiguity.

        `relative` carries a default so that test doubles which wrap this
        function with their own fixed signature keep working; the default is
        the basename ambiguity itself, so the default cannot be the fence.
        This is the fence, and it is DERIVED rather than written down: every
        shipped module is parsed and every call site is required to pass the
        argument. A hand-kept list of call sites would go stale the first time
        somebody added one — which is the whole history of this row.
        """

        missing = []
        sites = 0
        for module in sorted(SHIPPED_PACKAGE.rglob("*.py")):
            tree = ast.parse(module.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                function = node.func
                name = (
                    function.attr
                    if isinstance(function, ast.Attribute)
                    else getattr(function, "id", None)
                )
                if name != "_locked_path":
                    continue
                sites += 1
                if not any(word.arg == "relative" for word in node.keywords):
                    missing.append(
                        "%s:%d" % (module.relative_to(SHIPPED_PACKAGE.parent), node.lineno)
                    )

        self.assertEqual([], missing)
        # A count pin beside the derivation: if a refactor collapsed the call
        # sites to none, the emptiness above would pass while witnessing
        # nothing. This does not pin the exact number — that would red on every
        # ordinary edit — only that the sweep still had a population to sweep.
        self.assertGreaterEqual(sites, 30, sites)


# LOCK-2. Every function in the shipped tree that takes an advisory lock ITSELF,
# with the reason it does not route through the shared ledger lock. The ledger
# lock is `jsonl._locked_path`; every other entry is a DIFFERENT lock class with
# its own timeout, ordering domain and refusal vocabulary.
#
# This is an allowlist and not a prohibition because 13 of these are legitimate:
# a blanket "only _locked_path may flock" would red on twelve correct call sites
# and teach the next reader to disable the check. What it buys is that a NEW
# lock implementation cannot appear in silence — the author must either route it
# through the shared helper or come here and say why not.
#
# `update_consent.py::_locked` is the entry that is NOT here: it used to be, and
# LOCK-2 routed it through `_locked_path`. Its absence is this row's regression
# guard.
_ADVISORY_LOCK_SITES = {
    ("floati/bridge_rebank.py", "_apply_lock"):
        "home-wide bridge writer custody shared by update/apply/replay and the private adoption tool; "
        "covers selector, banks, configurations and receipts outside bus ledgers, with bridge_rebank_busy refusal",
    ("floati/jsonl.py", "_locked_path"):
        "THE shared ledger lock; the one LOCK-1's coordinate census fences",
    ("floati/bus_epoch.py", "_acquire_epoch_descriptor"):
        "epoch descriptor, held across a roll rather than one transaction",
    ("floati/bus_epoch.py", "epoch_guard"):
        "the epoch guard that _locked_path itself defers to for lock ORDER",
    ("floati/car_fence.py", "_acquire"):
        "descriptor-confined car fence; locks retained work directory and leaf "
        "after epoch guard, before recipient and ledger locks",
    ("floati/claude_hook_relay.py", "_gate_directory"):
        "nonblocking per-session relay watermark lease held across the inbox scan and context flush; "
        "concurrent hooks skip instead of waiting, outside the shared ledger lock class",
    ("floati/cross_keystore.py", "_issue_recorded"):
        "per-slot intent inode locked before publication and inherited by the key-store helper "
        "so a backend write can remain fenced after its caller exits",
    ("floati/cross_keystore.py", "_recovered"):
        "nonblocking probe and exclusive settlement of the same intent inode; "
        "a held lease reads OUTSTANDING without a ledger-lock wait",
    ("floati/cross_pair_material.py", "exclusive"):
        "the machine's one attended pairing ceremony, a nonblocking flock on the private "
        "cross/staging directory that refuses cross_pairing_busy at once instead of waiting; "
        "it guards no ledger, so it has no root-relative wait coordinate",
    ("floati/cross_pair_material.py", "recover_dead_pairings"):
        "a nonblocking probe of that same ceremony lock, held while the staging of dead ceremonies goes; "
        "a live pairing keeps it, and the caller reports the staging unknown instead of waiting",
    ("floati/cross_address.py", "__enter__"):
        "one machine's sends, asks and replies taking turns, a polled nonblocking flock on the existing cross-keystore "
        "directory; it refuses cross_sending_busy inside the send's own 60 s and guards no ledger",
    ("floati/cross_channel.py", "_pairing"):
        "two nonblocking probes of that same ceremony lock: a fresh descriptor must be refused and the "
        "borrower's own must hold it, which proves who asks to borrow the port; neither ever waits",
    ("floati/cross_keystore.py", "_exclusion"):
        "the root's provenance exclusion on the root's own directory, outside the journal "
        "restore set and never created by a reader; re-entrant per thread, and taken "
        "nonblocking for the maintenance grant",
    ("floati/cross_keystore.py", "hold"):
        "the key-store adapter's own files, a flock on its owner record: writers share it with a bounded wait and "
        "answer UNKNOWN, clean-up and retirement take it alone and never wait; it guards no ledger",
    ("floati/cross_keystore.py", "_abandoned"):
        "nonblocking probe of a staging file's own lock, so a file that its writer still holds is never removed",
    ("floati/planes.py", "_cas_lock"):
        "outer CAS lock; its own cas_lock_timeout vocabulary and budget",
    ("floati/planes.py", "_existing_cas_read_lock"):
        "non-blocking probe of a CAS lock, never a wait",
    ("floati/cli.py", "_existing_lock_is_held"):
        "non-blocking liveness probe of somebody else's lock file",
    ("floati/fleet_update_receipts.py", "acquire"):
        "update-receipt lease held ACROSS calls, not scoped to one block",
    ("floati/fleet_update_receipts.py", "release"):
        "the release half of that same cross-call lease",
    ("floati/wake_daemon.py", "acquire"):
        "daemon pidfile lease held for the process lifetime",
    ("floati/wake_daemon.py", "release"):
        "the release half of the daemon pidfile lease",
    ("floati/wake_control.py", "_lock"):
        "wake control file, outside every ledger plane",
    ("floati/wiring_journal.py", "append"):
        "deployment journal inode held from prefix validation through durable append; "
        "the journal itself binds the lock to the bytes being chained, without a bus-ledger sidecar",
    ("floati/seat_declaration.py", "__init__"):
        "seat declaration lease taken in a constructor, released on close",
    ("floati/waiter_invocation.py", "__init__"):
        "nonqueueing root/node/session invocation lease retained through the native waiter "
        "lifecycle and final stdout flush; concurrent duplicates exit instead of waiting",
    ("floati/waiter_invocation.py", "retire_waiter_invocations"):
        "the same invocation lease held across cooperative retirement and teardown, outside "
        "the node guard so the holder can publish its exit; excludes successor invocations",
    ("floati/worker_launch_anchors.py", "worker_runner_anchor"):
        "private parent-provenance lease held before worker launch through finalized cleanup, "
        "not a ledger append; an unfinalized anchor is retained after a crash",
    ("floati/worker_launch_anchors.py", "live_worker_runner_pids"):
        "nonblocking probe of that parent-provenance lease; unlocked or unproved anchors "
        "suppress host-worker exemption rather than proving launched work has exited",
}


class LockWaitDefaultTests(unittest.TestCase):
    """The shared lock gained a way to end a wait early. Every caller that does not ask for it keeps the old wait."""

    def _refused_after(self, **options):
        with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as directory:
            path = Path(directory) / "events.jsonl.lock"
            with path.open("a+b") as held:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX)
                started = time.monotonic()
                with self.assertRaises(ProtocolRefusal) as refused:
                    with jsonl._locked_path(path, exclusive=True, relative="events.jsonl.lock", **options):
                        self.fail("the lock was taken while another descriptor held it")
                return refused.exception, time.monotonic() - started

    def test_a_caller_that_says_nothing_waits_the_ledgers_second_and_gets_the_same_refusal(self) -> None:
        refusal, waited = self._refused_after()
        self.assertEqual(1.0, jsonl.LOCK_TIMEOUT_SECONDS)
        self.assertEqual(("ledger_lock_timeout", "events.jsonl.lock lock remained contended for 1 second"),
                         (refusal.code, refusal.detail))
        self.assertEqual({"kind": "transient", "action": "retry_once", "delay_seconds": 1, "holder": "unknown"},
                         refusal.remedy)
        self.assertGreaterEqual(waited, 1.0)
        self.assertLess(waited, 3.0)

    def test_only_an_answer_of_yes_ends_a_wait_early(self) -> None:
        self.assertGreaterEqual(self._refused_after(_give_up=lambda: False)[1], 1.0)
        refusal, waited = self._refused_after(_give_up=lambda: True)
        self.assertEqual("ledger_lock_timeout", refusal.code)
        self.assertLess(waited, 0.9)


class WhoWaitsLongerForTheCrossJournalTests(unittest.TestCase):
    """R12 Am5.9 names every command that waits 8 s for the cross journal. A new one is added here on purpose."""

    SET_IT = {("cross_peer.py", "__init__"), ("cross_optin.py", "_run_disable"),
              ("cross_pair_installed.py", "run_unpair"),
              # F1 addendum (23 December 2026): pairing, and reading the other machines' messages, wait as traffic does.
              # A read with local rows to show does not: `_wait_until` and `_disk` then set nothing longer.
              ("cross_pair_services.py", "__init__"), ("cross_inbox.py", "_wait_until"), ("cross_inbox.py", "_disk")}
    # Whoever opens the installed traffic services gets the wait with them (`InstalledPeer.__init__`).
    OPEN_THE_SERVICES = {
        ("cli.py", "_peer"): "send, ask",
        ("cli.py", "_peer_reply"): "reply, presenting a question",
        ("cli.py", "_inbox"): "inbox",
        ("cli.py", "_ack"): "ack of a message from another machine",
        ("inbound_hold.py", "_account_remote_rejection"): "recording a rejected message from another machine",
        ("cross_listen.py", "run_listen"): "the listener",
        ("cross_pair_installed.py", "_peer"): "cross prune",
        ("cross_optin.py", "_installed_services"): "the SSH endpoint and the SSH pairing relay",
    }

    def test_exactly_the_named_commands_wait_longer(self) -> None:
        services = {"open_peer", "_installed_peer", "_installed_services"}
        setting, opening = set(), set()
        for path in sorted((pathlib.Path(jsonl.__file__).parent).glob("*.py")):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                here = path.name, function.name
                for node in ast.walk(function):
                    if isinstance(node, ast.Assign) and any(
                            isinstance(target, ast.Attribute) and target.attr == "lock_wait" for target in node.targets
                    ) and not (isinstance(node.value, ast.Constant) and node.value.value is None):
                        setting.add(here)
                    if isinstance(node, ast.ImportFrom) and node.module == "cross_optin" and any(
                            name.name in services for name in node.names):
                        opening.add(here)
                    if path.name == "cross_optin.py" and isinstance(node, ast.Call) and getattr(
                            node.func, "id", None) in services:
                        opening.add(here)
        self.assertEqual(self.SET_IT, setting)
        self.assertEqual(set(self.OPEN_THE_SERVICES), opening)


class AdvisoryLockImplementationCensusTests(unittest.TestCase):
    """LOCK-2 — a second lock implementation must not appear in silence."""

    maxDiff = None

    @staticmethod
    def _lock_taking_functions() -> set:
        found = set()
        for module in sorted(SHIPPED_PACKAGE.rglob("*.py")):
            tree = ast.parse(module.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for call in ast.walk(node):
                    if (
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Attribute)
                        and call.func.attr in ("flock", "lockf")
                    ):
                        found.add(
                            (
                                module.relative_to(SHIPPED_PACKAGE.parent).as_posix(),
                                node.name,
                            )
                        )
        return found

    def test_every_advisory_lock_implementation_is_declared(self) -> None:
        """Catches a second lock implementation the coordinate fence cannot see."""
        observed = self._lock_taking_functions()
        declared = set(_ADVISORY_LOCK_SITES)

        undeclared = sorted(observed - declared)
        self.assertEqual(
            [], undeclared,
            "a new advisory lock implementation appeared. Route it through "
            "floati.jsonl._locked_path so its refusal carries a root-relative "
            "coordinate and LOCK-1's census can see it, or declare it in "
            "_ADVISORY_LOCK_SITES with the reason it is a different lock class.",
        )
        # Both directions: a declaration whose site is gone is a stale reason,
        # and a stale reason is how an allowlist becomes a place names go to die.
        self.assertEqual([], sorted(declared - observed))

    def test_the_update_consent_ledger_no_longer_locks_for_itself(self) -> None:
        """Catches LOCK-2 being reverted: the second implementation returning."""
        observed = self._lock_taking_functions()

        self.assertNotIn(("floati/update_consent.py", "_locked"), observed)
        self.assertIn(("floati/jsonl.py", "_locked_path"), observed)
        # And the module must not even import the lock primitive any more: a
        # lingering `import fcntl` keeps it READING like a lock implementation.
        source = (SHIPPED_PACKAGE / "update_consent.py").read_text(encoding="utf-8")
        self.assertNotIn("import fcntl", source)


if __name__ == "__main__":
    unittest.main()
