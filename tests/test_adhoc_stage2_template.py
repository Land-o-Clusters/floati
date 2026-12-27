"""Headless bounds use real disposable providers, never native account state."""

from __future__ import annotations

from tests.readiness import wait_until

import contextlib
import os
import select
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from floati.adapters.claude import ClaudeHeadlessAdapter
from floati.adapters.codex_live import CodexAppServerAdapter
from floati.adapters.headless_template import HarnessProfile, HeadlessProfileAdapter
from floati.worker_errors import WorkerAdapterFailure
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_headless_worker_protocol import headless_adapter_types


# spawn() takes one deadline for workspace setup (git init) and the provider.
# Tests state the provider's own time at drive(), so this only bounds setup.
# It exceeds the silent provider's 10 s elapsed bound, so that bound cannot be
# met by waiting out the spawn deadline instead of drive's.
SETUP_SECONDS = 30


class AdhocStage2TemplateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.parent = self.directory / "work"
        for module in ("floati.adapters.headless_template", "floati.adapters.codex_live"):
            patcher = mock.patch(module + "._WORKSPACE_PARENT", self.parent)
            patcher.start()
            self.addCleanup(patcher.stop)

    def population(self):
        # Shared transport runs once; any future override earns its own run.
        transport = ("spawn", "drive", "_read_bounded", "_wait", "_terminate")
        return [HeadlessProfileAdapter, *(adapter for adapter in headless_adapter_types()
            if any(getattr(adapter, method) is not getattr(HeadlessProfileAdapter, method)
                   for method in transport))]

    def spawn(self, adapter_type, body, *, isolate=True):
        label = adapter_type.__name__
        script = self.directory / (label + ".py")
        script.write_text(body, encoding="utf-8")
        profile = HarnessProfile(name=adapter_type.name,
            command=("/usr/bin/python3", "-B", str(script)), stderr_name=label + ".stderr")
        adapter = adapter_type(profile, isolate_process_group=isolate)
        self.addCleanup(adapter.cancel)
        # spawn() refuses a workspace that exists, and one test may spawn twice.
        work = "work-" + label
        while (self.parent / work).exists():
            work += "-again"
        item = {"id": work, "workspace": str(self.parent / work),
                "title": "disposable bound probe"}
        handle = adapter.spawn(item, deadline_seconds=SETUP_SECONDS)
        return adapter, handle

    def git_on_path(self, body):
        # An executable `git` first on PATH, found the way the product finds it.
        tools = self.directory / "tools"
        tools.mkdir()
        shim = tools / "git"
        shim.write_text("#!/usr/bin/python3\nimport os, sys, time\n" + body, encoding="utf-8")
        shim.chmod(0o700)
        return mock.patch.dict(os.environ,
            {"PATH": str(tools) + os.pathsep + os.environ.get("PATH", os.defpath)})

    def assert_silent_provider_is_cut_off(self, adapter_type):
        # A blocking stdout read would wait for the provider's sleep instead.
        adapter, handle = self.spawn(adapter_type, "import time\ntime.sleep(30)\n")
        started = time.monotonic()
        with self.assertRaises(WorkerAdapterFailure) as caught:
            adapter.drive(handle, deadline_seconds=0.25)
        self.assertEqual("deadline_exceeded", caught.exception.code)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIsNotNone(handle.process.returncode)

    def test_silent_native_provider_cannot_wait_past_its_deadline(self):
        for adapter_type in self.population():
            with self.subTest(adapter=adapter_type.__name__):
                self.assert_silent_provider_is_cut_off(adapter_type)

    def test_slow_workspace_setup_does_not_spend_the_provider_deadline(self):
        # git init alone now takes longer than the provider's whole 0.25 s.
        real_git = shutil.which("git")
        calls = self.directory / "slow-git-calls"
        record = f"open({str(calls)!r}, 'a').write('x')\n"
        resume = f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n"
        with self.git_on_path(record + "time.sleep(0.5)\n" + resume):
            for adapter_type in self.population():
                with self.subTest(adapter=adapter_type.__name__):
                    self.assert_silent_provider_is_cut_off(adapter_type)
        # Without this, a product that stopped using PATH would skip the delay.
        self.assertGreaterEqual(len(calls.read_text()), len(self.population()))

    def setup_failure(self, adapter_type, seconds):
        """What spawn() raises when Git setup gets `seconds` and does not finish."""
        command = ("/usr/bin/python3",)
        if issubclass(adapter_type, HeadlessProfileAdapter):
            adapter = adapter_type(HarnessProfile(name=adapter_type.name, command=command))
        else:
            adapter = adapter_type(command)
        self.addCleanup(adapter.cancel)
        work = "work-" + adapter_type.__name__
        item = {"id": work, "workspace": str(self.parent / work), "title": "setup probe"}
        with mock.patch("floati.adapters.claude._WORKSPACE_PARENT", self.parent),\
                self.assertRaises(WorkerAdapterFailure) as caught:
            adapter.spawn(item, deadline_seconds=seconds)
        return caught.exception

    def every_git_setup(self):
        # The headless ones, and the two native adapters that set up the same way.
        return [*self.population(), ClaudeHeadlessAdapter, CodexAppServerAdapter]

    def test_setup_that_runs_out_of_time_is_reported_as_a_deadline(self):
        # git init never finishes, so only the worker's own budget can end it.
        with self.git_on_path("time.sleep(30)\n"):
            for adapter_type in self.every_git_setup():
                with self.subTest(adapter=adapter_type.__name__):
                    failure = self.setup_failure(adapter_type, 0.5)
                    self.assertEqual("process_timeout", failure.code)
                    self.assertIn("timed out", failure.detail)

    def test_failing_git_in_setup_is_still_reported_as_a_git_failure(self):
        with self.git_on_path("sys.stderr.write('fatal: planted\\n')\nsys.exit(128)\n"):
            for adapter_type in self.every_git_setup():
                with self.subTest(adapter=adapter_type.__name__):
                    failure = self.setup_failure(adapter_type, SETUP_SECONDS)
                    self.assertEqual("git_finalize_failed", failure.code)
                    self.assertEqual("fatal: planted", failure.detail)

    def drive_provider_that_ends(self, adapter_type, after_deadline, *,
                                 closes_first, stalls=None, exit_code=0):
        """Run one real provider against a real deadline it is told about.

        It ends `after_deadline` seconds past that deadline (before it, when
        negative), or at once when None. `stalls` makes the controller wake late,
        as on a loaded host, from its read ("select") or from its wait for the
        exit ("wait"): only once the provider has exited and the deadline passed.
        """
        closing = "os.close(1); os.close(2)\n" if closes_first else ""
        adapter, handle = self.spawn(adapter_type,
            "import os, time\nfrom pathlib import Path\n"
            + closing +
            "Path('.floati/ready').touch()\n"
            "told = Path('.floati/deadline')\n"
            "while not told.exists():\n    time.sleep(0.005)\n"
            + ("" if after_deadline is None else
               f"end = float(told.read_text()) + {after_deadline!r}\n"
               "while time.clock_gettime(time.CLOCK_MONOTONIC) < end:\n"
               "    time.sleep(0.005)\n") +
            "Path('.floati/ended').write_text(repr(time.clock_gettime(time.CLOCK_MONOTONIC)))\n"
            f"os._exit({exit_code})\n")
        evidence = handle.filesystem_workspace / ".floati"
        wait_until((evidence / "ready").exists, "provider startup")
        handle.deadline = time.monotonic() + (30 if after_deadline is None else 0.5)
        # Some macOS Pythons start time.monotonic() from zero in each process,
        # so the provider is told the deadline on the system clock.
        shared_deadline = (time.clock_gettime(time.CLOCK_MONOTONIC)
                           + handle.deadline - time.monotonic())
        (evidence / "deadline.part").write_text(repr(shared_deadline))
        os.replace(evidence / "deadline.part", evidence / "deadline")

        def stall():
            wait_until(lambda: handle.process.poll() is not None, "provider exit")
            while time.monotonic() <= handle.deadline:
                time.sleep(0.01)

        def late_select(readers, writers, errors, timeout):
            stall()
            return select.select(readers, writers, errors, 0)

        class LateJoin(threading.Thread):
            def join(self, timeout=None):
                stall()
                super().join(timeout)

        headless = "floati.adapters.headless_template."
        stand_ins = {
            None: [],
            "select": [mock.patch(headless + "select", SimpleNamespace(select=late_select))],
            # A wait for an exit either joins a waiting thread or sleeps
            # between polls; hold the controller in whichever it does.
            "wait": [
                mock.patch(headless + "threading",
                           SimpleNamespace(Thread=LateJoin), create=True),
                mock.patch(headless + "time", SimpleNamespace(
                    monotonic=time.monotonic, sleep=lambda seconds: stall()))],
        }[stalls]
        try:
            with contextlib.ExitStack() as held:
                for stand_in in stand_ins:
                    held.enter_context(stand_in)
                outcome = adapter.drive(handle, deadline_seconds=3600)["return_code"]
        except WorkerAdapterFailure as failure:
            outcome = failure.code
        if after_deadline is not None:
            # The provider's own reading: it ended on the side the case names.
            ended = float((evidence / "ended").read_text())
            self.assertEqual(after_deadline > 0, ended > shared_deadline)
        return outcome

    def test_a_provider_that_exits_after_the_deadline_is_not_a_success(self):
        # Output closes in time, the exit comes late, the controller wakes later.
        for adapter_type in self.population():
            with self.subTest(adapter=adapter_type.__name__):
                self.assertEqual("deadline_exceeded", self.drive_provider_that_ends(
                    adapter_type, 0.05, closes_first=True, stalls="wait"))

    def test_output_that_ends_after_the_deadline_is_not_a_success(self):
        # The read waits past its own timeout and then finds both pipes closed.
        for adapter_type in self.population():
            with self.subTest(adapter=adapter_type.__name__):
                self.assertEqual("deadline_exceeded", self.drive_provider_that_ends(
                    adapter_type, 0.05, closes_first=False, stalls="select"))

    def test_a_provider_that_ends_in_time_is_a_success(self):
        for adapter_type in self.population():
            for closes_first in (True, False):
                with self.subTest(adapter=adapter_type.__name__, closes_first=closes_first):
                    self.assertEqual(0, self.drive_provider_that_ends(
                        adapter_type, None, closes_first=closes_first))

    def test_a_late_failing_exit_keeps_its_own_reason(self):
        adapter_type = HeadlessProfileAdapter
        self.assertEqual("process_failed", self.drive_provider_that_ends(
            adapter_type, 0.05, closes_first=True, stalls="wait", exit_code=3))

    def test_a_controller_that_wakes_late_still_counts_an_exit_in_time(self):
        for adapter_type in self.population():
            with self.subTest(adapter=adapter_type.__name__):
                self.assertEqual(0, self.drive_provider_that_ends(
                    adapter_type, -0.25, closes_first=True, stalls="wait"))

    def test_stderr_overflow_cannot_be_a_success_or_unbounded_evidence(self):
        # Success-shaped stdout cannot hide a separate stderr byte overflow.
        for adapter_type in self.population():
            with self.subTest(adapter=adapter_type.__name__):
                adapter, handle = self.spawn(adapter_type,
                    "import os\nos.write(1, b'{}\\n')\n"
                    "for _ in range(129):\n    os.write(2, b'x' * 8192)\n")
                with self.assertRaises(WorkerAdapterFailure) as caught:
                    adapter.drive(handle, deadline_seconds=5)
                self.assertEqual("output_limit_exceeded", caught.exception.code)
                self.assertLessEqual(handle.stderr_path.stat().st_size, 1_048_576)
                self.assertIsNotNone(handle.process.returncode)

    def test_forced_native_cleanup_reaps_before_returning(self):
        # Ignoring TERM takes the actual KILL path. Shorten only its grace wait;
        # the process, signal delivery and final wait/reap remain real.
        adapter, handle = self.spawn(HeadlessProfileAdapter,
            "import signal, time\nfrom pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path('.floati/provider-ready').touch()\ntime.sleep(180)\n", isolate=False)
        ready = handle.filesystem_workspace / ".floati/provider-ready"
        wait_until(ready.exists, "fake provider TERM handler")
        original_wait = handle.process.wait
        try:
            with mock.patch.object(handle.process, "wait",
                    side_effect=lambda timeout=None: original_wait(timeout=min(timeout or 10, 0.05))):
                adapter.cancel()
            self.assertIsNotNone(handle.process.returncode,
                "cancellation must reap the KILLed child before relinquishing ownership")
        finally:
            # Own only this fixture child even when the pre-fix assertion fails.
            if handle.process.poll() is None:
                handle.process.kill()
            original_wait(timeout=5)

    def test_concurrent_native_streams_keep_bounded_stderr_and_raw_stdout(self):
        adapter, handle = self.spawn(HeadlessProfileAdapter,
            "import os, threading\n"
            "def stderr():\n    for _ in range(32):\n        os.write(2, b'x' * 8192)\n"
            "writer = threading.Thread(target=stderr)\nwriter.start()\n"
            "os.write(1, b'provider diagnostic, not JSON\\n')\nwriter.join()\n")
        result = adapter.drive(handle, deadline_seconds=5)
        self.assertEqual({"raw": "provider diagnostic, not JSON\n"}, result["payload"])
        self.assertEqual(b"x" * 262_144, handle.stderr_path.read_bytes())
        self.assertEqual(0, handle.process.returncode)

    def test_provider_cannot_bypass_output_limit_by_writing_evidence_file(self):
        # The provider can write the fresh workspace. Its diagnostic path must
        # still be read with a bound even when bytes did not arrive on stderr.
        adapter, handle = self.spawn(HeadlessProfileAdapter,
            "from pathlib import Path\nimport os\n"
            "Path('.floati/HeadlessProfileAdapter.stderr').write_bytes(b'x' * 1_048_577)\n"
            "os.write(1, b'{}\\n')\n")
        with self.assertRaises(WorkerAdapterFailure) as caught:
            adapter.drive(handle, deadline_seconds=5)
        self.assertEqual("output_limit_exceeded", caught.exception.code)
        self.assertIsNotNone(handle.process.returncode)

    def test_unproved_owned_group_cannot_be_reported_as_cleaned(self):
        # A reaped leader is insufficient when signal-zero still observes its
        # exact owned group. Only that observation is simulated; this child and
        # all actual termination/wait operations remain real.
        adapter, handle = self.spawn(HeadlessProfileAdapter,
            "import time\ntime.sleep(30)\n")
        real_killpg = os.killpg

        def group_observation(group, signum):
            if group == handle.process.pid and signum == 0:
                return None
            return real_killpg(group, signum)

        with mock.patch("floati.adapters.headless_template.os.killpg",
                side_effect=group_observation):
            with self.assertRaises(WorkerAdapterFailure) as caught:
                adapter.cancel()
        self.assertEqual("process_timeout", caught.exception.code)
        self.assertIsNotNone(adapter._active_process,
            "an unresolved group must remain owned for cleanup recovery")

    def test_real_background_provider_group_is_absent_after_deadline(self):
        # The supervisor owns waitpid for its TERM-ignoring descendant. Keeping
        # that parent alive avoids an orphan whose reaping we cannot prove.
        child = ("import signal,time\nfrom pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path('.floati/descendant-ready').touch()\ntime.sleep(180)\n")
        adapter, handle = self.spawn(HeadlessProfileAdapter,
            "import subprocess,time,os,signal\nfrom pathlib import Path\n"
            "child = subprocess.Popen(['/usr/bin/python3', '-B', '-c', " + repr(child) + "], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "def stop(signum, frame):\n"
            "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "    child.kill()\n    child.wait(timeout=3)\n"
            "    Path('.floati/descendant-reaped').touch()\n    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "while not Path('.floati/descendant-ready').exists():\n    time.sleep(0.01)\n"
            "Path('.floati/supervisor-ready').touch()\nos.write(1, b'{}\\n')\n"
            "while True:\n    time.sleep(1)\n")
        ready = handle.filesystem_workspace / ".floati/supervisor-ready"
        wait_until(ready.exists, "supervisor child ownership")
        with self.assertRaises(WorkerAdapterFailure) as caught:
            adapter.drive(handle, deadline_seconds=0.25)
        self.assertEqual("deadline_exceeded", caught.exception.code)
        self.assertIsNotNone(handle.process.returncode)
        self.assertIsNone(adapter._active_process)
        self.assertTrue((handle.filesystem_workspace / ".floati/descendant-reaped").is_file())
        with self.assertRaises(ProcessLookupError):
            os.killpg(handle.process.pid, 0)


if __name__ == "__main__":
    unittest.main()
