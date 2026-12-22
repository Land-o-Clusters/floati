"""The receipt prefix read must not mistake a sibling's append for tampering.

FLOATI-LEDGER-RECEIPT-CONCURRENT-READ-1. Measured on ext4: write() advances
mtime/ctime when it begins and the new size becomes visible a moment later. A
reader whose two fstats straddle that moment sees the SAME size and a NEWER
version, which is exactly the same-size-rewrite predicate of the guard in
floati/jsonl.py _transact_worker_receipt, and the controller dies with
ledger_identity_changed_during_read.

The tests pause the reader between its two prefix fstats and put one sibling
append, held in that mid-write state, inside the pause. No sleeps, polls or
retries: every handoff is an Event, and each Event wait is only bounded by a
safety timeout that a passing run never reaches.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from floati import jsonl
from floati.errors import IntegrityFailure
from floati.ids import uuid7_hex
from floati.planes import AuthorityGrantStore
from floati.registry import Registry
from floati.root import FloatiRoot
from floati.work import WorkLog
from floati.workers import WorkerReceipts

EVENT_SECONDS = 30


class WorkerReceiptPrefixReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = FloatiRoot.open_direct_home(Path(temporary.name) / "fleet", create=True)
        self.now = datetime.now(timezone.utc)
        Registry(self.root).register("builder", "Codex")
        work = WorkLog(self.root)
        self.item = work.add("prefix read", "builder", [], now=self.now)
        AuthorityGrantStore(self.root).claim("work-claims", "builder", 60, 60, self.now)
        work.claim(self.item["id"], "builder", "work-claims", 1, now=self.now)
        self.receipts = WorkerReceipts(self.root)
        self.path = self.root.resolve_relative("receipts/workers.jsonl")
        self.seed = self.receipts.append(
            "worker-" + uuid7_hex(), self.item["id"], "builder", "fixture", "claim", None, [], now=self.now)
        self.original = self.path.read_bytes()

    def reader(self):
        """The receipt append whose prefix read is paused: a spawn on the seeded session."""
        return self.receipts.append(
            self.seed["session_id"], self.item["id"], "builder", "fixture", "spawn", None, [], now=self.now)

    @contextmanager
    def paused_between_prefix_fstats(self, action, after=None):
        """Run `action` on the reader thread after its prefix read and before its second fstat.

        `action` runs inside whatever the reader holds at that point, so with the
        receipt lock held shared around the read it runs with that lock held.
        `after` runs once the second fstat has returned, whatever it decided.
        """
        native = os.fstat
        reader = threading.get_ident()
        code = jsonl._transact_worker_receipt.__code__
        ledger = self.path.stat()
        seen = []

        def fstat(descriptor, *args, **kwargs):
            if threading.get_ident() != reader or sys._getframe(1).f_code is not code:
                return native(descriptor, *args, **kwargs)
            status = native(descriptor, *args, **kwargs)
            if (status.st_dev, status.st_ino) != (ledger.st_dev, ledger.st_ino):
                return status
            seen.append(status)
            if len(seen) != 2:
                return status
            action()
            try:
                return native(descriptor, *args, **kwargs)
            finally:
                if after is not None:
                    after()

        with mock.patch.object(os, "fstat", fstat):
            yield
        self.assertGreaterEqual(len(seen), 2, "the reader never reached its second prefix fstat")

    def test_sibling_append_in_flight_during_prefix_read_cannot_fail_the_reader(self):
        """A sibling's append, caught between its mtime update and its size update, is not tampering.

        At the base nothing stops the sibling from writing while the reader is
        between its fstats, the reader sees the same size and a newer mtime, and
        its append raises ledger_identity_changed_during_read. With the receipt
        lock held shared around the read, the sibling cannot reach its write
        until the reader has released the lock, so the reader never sees it.
        """
        record = dict(self.seed, id="worker-receipt-" + uuid7_hex(),
                      session_id="worker-" + uuid7_hex(), work_item_id="work-" + uuid7_hex())
        reached, resume = threading.Event(), threading.Event()
        state, errors, observed, outcome = {}, [], {}, {}

        def sibling_append():
            try:
                jsonl._transact_worker_receipt(self.root, record, lambda existing: (lambda suffix: None))
            except BaseException as exc:  # handed to the test thread, never swallowed
                errors.append(exc)
            finally:
                state["finished"] = True
                reached.set()

        writer = threading.Thread(target=sibling_append, name="sibling-writer")
        native_write, native_sleep = os.write, time.sleep

        def write(descriptor, data):
            if threading.current_thread() is writer:
                # The kernel's mid-write state, observable and nothing more: the
                # times move now, the size follows when the copy is done.
                status = os.fstat(descriptor)
                os.utime(descriptor, ns=(status.st_atime_ns, status.st_mtime_ns + 1_000_000))
                state["in_flight"] = True
                reached.set()
                resume.wait(EVENT_SECONDS)
            return native_write(descriptor, data)

        def sleep(seconds):
            if threading.current_thread() is writer:
                state["blocked_on_lock"] = True  # the sibling is polling for the receipt lock
                reached.set()
            return native_sleep(seconds)

        def pause():
            before = self.path.stat()
            writer.start()
            observed["reached"] = reached.wait(EVENT_SECONDS)
            observed["state"] = dict(state)
            after = self.path.stat()
            observed["ledger_untouched"] = (
                (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns))

        with mock.patch.object(os, "write", write), mock.patch.object(time, "sleep", sleep):
            try:
                with self.paused_between_prefix_fstats(pause, after=resume.set):
                    try:
                        outcome["record"] = self.reader()
                    except IntegrityFailure as exc:
                        outcome["failure"] = exc.code
            finally:
                resume.set()
                writer.join(EVENT_SECONDS)
        self.assertTrue(observed["reached"], "the sibling neither wrote nor waited for the lock")
        self.assertNotIn("failure", outcome, "the reader failed on a sibling's append")
        self.assertEqual({"blocked_on_lock": True}, observed["state"],
                         "the sibling must be waiting on the receipt lock while the reader holds the read")
        self.assertTrue(observed["ledger_untouched"], "the sibling wrote while the reader held the read")
        self.assertEqual([], errors)
        self.assertFalse(writer.is_alive())
        rows = self.receipts.records()
        self.assertEqual(3, len(rows))
        self.assertEqual({"claim", "spawn"}, {row["transition"] for row in rows})
        self.assertIn(record["id"], [row["id"] for row in rows])
        self.assertIn(outcome["record"]["id"], [row["id"] for row in rows])

    def test_prefix_tampering_by_a_non_locking_writer_is_still_refused(self):
        """Tampering does not ask for the receipt lock, so holding it shared must not hide it."""
        def truncate():
            os.truncate(self.path, len(self.original) // 2)

        def same_size_rewrite():
            self.path.write_bytes(self.original.replace(b'"fixture"', b'"changed"'))

        def metadata_only():
            status = self.path.stat()
            os.utime(self.path, ns=(status.st_atime_ns, status.st_mtime_ns + 5_000_000))

        def rotated():
            replacement = self.path.with_suffix(".replacement")
            replacement.write_bytes(self.original)
            os.replace(replacement, self.path)

        for action in (truncate, same_size_rewrite, metadata_only, rotated):
            with self.subTest(action=action.__name__):
                self.path.write_bytes(self.original)
                with self.paused_between_prefix_fstats(action):
                    with self.assertRaises(IntegrityFailure) as caught:
                        self.reader()
                self.assertEqual("ledger_identity_changed_during_read", caught.exception.code)
                self.assertNotIn(b'"spawn"', self.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
