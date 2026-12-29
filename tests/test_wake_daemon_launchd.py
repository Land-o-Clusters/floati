from __future__ import annotations

from floati import fixture_ids as public_ids

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from floati.errors import ProtocolRefusal
from floati.registry import Registry
from floati.root import FloatiRoot
from floati.wake_daemon_adapters import adapter_contract_digest
from floati.wake_daemon_contract import (
    AdapterBindingStore,
    DaemonConsentLedger,
    DaemonCoordinate,
)
from tests.readiness import run_process
from tests.temp_roots import REAL_TEMP_ROOT


# Captured with `launchctl print` on macOS 26.6.2 (a disposable cloud Mac, 23 December 2026), from a job under a
# Floati listener label. Respelled: the home folder and the socket's random name. Nothing else.
_CAPTURED_JOB = "gui/501/com.landoclusters.floati.cross.b82ae2c86b7d36aad300da5e0ea85551"
_CAPTURED_RUNNING = _CAPTURED_JOB + """ = {
\tactive count = 1
\tpath = \x2fUsers/example/s89-f1/com.landoclusters.floati.cross.b82ae2c86b7d36aad300da5e0ea85551.plist
\ttype = LaunchAgent
\tstate = running

\tprogram = /usr/bin/python3
\targuments = {
\t\t/usr/bin/python3
\t\t\x2fUsers/example/s89-f1/worker.py
\t\t4
\t}

\tinherited environment = {
\t\tSSH_AUTH_SOCK => /var/run/com.apple.launchd.XXXXXXXXXX/Listeners
\t\tPATH => /opt/rlp/python-bin:/opt/homebrew/bin:/opt/homebrew/sbin:\x2fUsers/example/.cargo/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
\t}

\tdefault environment = {
\t\tPATH => /usr/bin:/bin:/usr/sbin:/sbin
\t}

\tenvironment = {
\t\tOSLogRateLimit => 64
\t\tXPC_SERVICE_NAME => com.landoclusters.floati.cross.b82ae2c86b7d36aad300da5e0ea85551
\t}

\tdomain = gui/501 [100002]
\tasid = 100002
\tminimum runtime = 30
\texit timeout = 5
\truns = 1
\tpid = 3253
\timmediate reason = speculative
\tforks = 0
\texecs = 3
\tinitialized = 1
\ttrampolined = 1
\tstarted suspended = 0
\tproxy started suspended = 0
\tchecked allocations = 0 (queried = 1)
\tchecked allocations reason = no host
\tchecked allocations flags = 0x0
\tlast exit code = (never exited)

\tresource coalition = {
\t\tID = 1007
\t\ttype = resource
\t\tstate = active
\t\tactive count = 1
\t\tname = com.landoclusters.floati.cross.b82ae2c86b7d36aad300da5e0ea85551
\t}

\tjetsam coalition = {
\t\tID = 1008
\t\ttype = jetsam
\t\tstate = active
\t\tactive count = 1
\t\tname = com.landoclusters.floati.cross.b82ae2c86b7d36aad300da5e0ea85551
\t}

\tspawn type = daemon (3)
\tjetsam priority = 40
\tjetsam memory limit (active) = (unlimited)
\tjetsam memory limit (inactive) = (unlimited)
\tjetsamproperties category = daemon
\tjetsam thread limit = 32
\tcpumon = default

\tproperties = keepalive | runatload | inferred program
}
"""
# The same job captured while it was still listed after `bootout`: only the state line differed.
_CAPTURED_STOPPING = _CAPTURED_RUNNING.replace("\tstate = running\n", "\tstate = SIGTERMed\n")
# A loaded job that was not running.
_CAPTURED_LOADED = """gui/501/com.landoclusters.floati.cross.43860afc3ab52d737c9ad81e3fc039fa = {
\tactive count = 0
\tpath = \x2fUsers/example/s89-f1/com.landoclusters.floati.cross.43860afc3ab52d737c9ad81e3fc039fa.plist
\ttype = LaunchAgent
\tstate = not running

\tprogram = /usr/bin/python3
\targuments = {
\t\t/usr/bin/python3
\t\t\x2fUsers/example/s89-f1/worker.py
\t\t0
\t}

\tinherited environment = {
\t\tSSH_AUTH_SOCK => /var/run/com.apple.launchd.XXXXXXXXXX/Listeners
\t\tPATH => /opt/rlp/python-bin:/opt/homebrew/bin:/opt/homebrew/sbin:\x2fUsers/example/.cargo/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
\t}

\tdefault environment = {
\t\tPATH => /usr/bin:/bin:/usr/sbin:/sbin
\t}

\tenvironment = {
\t\tOSLogRateLimit => 64
\t\tXPC_SERVICE_NAME => com.landoclusters.floati.cross.43860afc3ab52d737c9ad81e3fc039fa
\t}

\tdomain = gui/501 [100002]
\tasid = 100002
\tminimum runtime = 30
\texit timeout = 5
\truns = 0
\tlast exit code = (never exited)

\tspawn type = daemon (3)
\tjetsam priority = 40
\tjetsam memory limit (active) = (unlimited)
\tjetsam memory limit (inactive) = (unlimited)
\tjetsamproperties category = daemon
\tjetsam thread limit = 32
\tcpumon = default

\tproperties = inferred program
}
"""
# `launchctl print` of a label launchd does not have: exit 113, nothing on stdout.
CAPTURED_ABSENT_STDERR = ('Bad request.\nCould not find service "com.landoclusters.floati.cross.'
                          '00000000000000000000000000000000" in domain for user gui: 501\n')


def launchctl_print(pid: int | None, *, stopping: bool = False) -> str:
    """The captured output, with this test's process number; None is the loaded job with no process."""
    if pid is None:
        return _CAPTURED_LOADED
    return (_CAPTURED_STOPPING if stopping else _CAPTURED_RUNNING).replace("\tpid = 3253\n", f"\tpid = {pid}\n")


def check_revoke_keeps_an_unproven_job(case, manager, path, running) -> None:
    """Shared with the systemd twin: a revoke that cannot prove the stop leaves the job's file and can be repeated."""
    from floati.admin_cli import _wake_daemon_display

    first = manager(pid_alive=lambda pid: True)
    first.install()
    job_file = getattr(first, path)
    written = job_file.read_bytes()
    running()
    kept = first.revoke(idempotency_key="revoke-1")
    case.assertEqual(("unknown", "wake_daemon_stop_unproven", True),
                     (kept["state"], kept["reason_code"], kept["job_file_kept"]))
    case.assertEqual(4242, kept["observation"]["observed_pid"])
    case.assertEqual(written, job_file.read_bytes())
    with case.assertRaisesRegex(ProtocolRefusal, "consent_absent"):
        DaemonConsentLedger(case.root).require_active(case.coordinate)
    said = _wake_daemon_display(kept)
    case.assertIn(str(job_file), said)
    command = f"floati wake daemon revoke --root {case.root.path} --as {case.coordinate.node_id} --harness cursor"
    case.assertTrue(said.endswith(command), said)

    running()
    done = manager(pid_alive=lambda pid: False).revoke(idempotency_key="revoke-2")
    case.assertEqual(("revoked", None), (done["state"], done["reason_code"]))
    case.assertNotIn("job_file_kept", done)
    case.assertFalse(job_file.exists())
    with case.assertRaisesRegex(ProtocolRefusal, "consent_absent"):
        manager().revoke(idempotency_key="revoke-3")


def check_remove_stops_first(case, manager, path, running) -> None:
    """Shared with the systemd twin: a remove takes the file only behind a proven stop."""
    from floati.admin_cli import _wake_daemon_display

    first = manager(pid_alive=lambda pid: True)
    installed = first.install()
    job_file = getattr(first, path)
    written = job_file.read_bytes()
    running()
    kept = first.remove()
    case.assertEqual(("stop_unproven", "wake_daemon_stop_unproven", True),
                     (kept["state"], kept["reason_code"], kept["job_file_kept"]))
    case.assertEqual(4242, kept["observation"]["observed_pid"])
    case.assertEqual(written, job_file.read_bytes())
    said = _wake_daemon_display(kept)
    case.assertIn("nothing was removed", said)
    case.assertIn(str(job_file), said)
    command = f"floati wake daemon remove --root {case.root.path} --as {case.coordinate.node_id} --harness cursor"
    case.assertTrue(said.endswith(command), said)

    # A service manager that gives no answer proves nothing either.
    def silent(argv):
        raise subprocess.TimeoutExpired(argv, 10)

    with mock.patch("floati.wake_daemon_launchd.STOP_PROOF_SECONDS", 0.1):
        mute = manager(pid_alive=lambda pid: False, runner=silent).remove()
    case.assertEqual(("stop_unproven", True), (mute["state"], mute["job_file_kept"]))
    case.assertIn("nothing was removed", _wake_daemon_display(mute))
    case.assertEqual(written, job_file.read_bytes())

    # A digest somebody else asks for stops nothing.
    asked = len(case.runner.calls)
    with case.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
        first.remove(expected_plist_digest="0" * 64)
    case.assertEqual(asked, len(case.runner.calls))

    running()
    done = manager(pid_alive=lambda pid: False).remove(expected_plist_digest=installed["plist_digest"])
    case.assertEqual("removed", done["state"])
    case.assertFalse(job_file.exists())
    case.assertTrue({"stop", "bootout"} & {word for call in case.runner.calls[asked:] for word in call})


class _Launchctl:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.print_returncode = 113
        self.print_stdout = ""

    def __call__(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        returncode = self.print_returncode if argv[1] == "print" else 0
        stdout = self.print_stdout if argv[1] == "print" else ""
        if argv[1] == "bootout":  # launchd stops listing a booted-out job whose process has ended.
            self.print_returncode, self.print_stdout = 113, ""
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


class WakeDaemonLaunchAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet-alpha", create=True)
        Registry(self.root).register(public_ids.builder('a'), "worker")
        self.coordinate = DaemonCoordinate(self.root, public_ids.builder('a'), "cursor")
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.executable = self.base / "cursor-agent"
        self.executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.executable.chmod(0o700)
        AdapterBindingStore(self.root).write(
            self.coordinate,
            session_id="cursor-session-1",
            workspace=self.workspace,
            executable=self.executable,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("cursor"),
            binding_epoch=1,
        )
        DaemonConsentLedger(self.root).consent(
            self.coordinate,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("cursor"),
            min_poll_seconds=1,
            max_poll_seconds=30,
            max_backoff_seconds=120,
            activation_epoch=1,
            idempotency_key="launchd-consent",
        )
        self.launcher = self.base / "installed" / "scripts" / "floati"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.launcher.chmod(0o700)
        self.launch_agents = self.base / "Library" / "LaunchAgents"
        self.runner = _Launchctl()

    def manager(self, *, pid_alive=None, runner=None):
        from floati.wake_daemon_launchd import LaunchAgentManager

        kwargs = {
            "installed_launcher": self.launcher,
            "launch_agents_directory": self.launch_agents,
            "uid": 501,
            "runner": runner or self.runner,
        }
        if pid_alive is not None:
            kwargs["pid_alive"] = pid_alive
        return LaunchAgentManager(self.coordinate, **kwargs)

    def test_preview_is_deterministic_closed_and_contains_no_listener(self) -> None:
        preview = self.manager().preview()
        self.assertEqual(
            {
                "Label",
                "ProgramArguments",
                "RunAtLoad",
                "KeepAlive",
                "ProcessType",
                "ThrottleInterval",
                "StandardOutPath",
                "StandardErrorPath",
            },
            set(preview["plist"]),
        )
        self.assertEqual(
            [
                str(self.launcher),
                "wake",
                "daemon",
                "serve",
                "--root",
                str(self.root.path),
                "--as",
                public_ids.builder('a'),
                "--harness",
                "cursor",
                "--activation-epoch",
                "1",
            ],
            preview["plist"]["ProgramArguments"],
        )
        self.assertEqual(
            hashlib.sha256(preview["encoded"]).hexdigest(),
            preview["plist_digest"],
        )
        self.assertNotIn(b"Sockets", preview["encoded"])
        self.assertEqual([], self.runner.calls)

    def test_grok_build_preview_is_bound_to_the_exact_closed_coordinate(self) -> None:
        from floati.wake_daemon_launchd import LaunchAgentManager

        coordinate = DaemonCoordinate(self.root, public_ids.builder('a'), "grok-build")
        AdapterBindingStore(self.root).write(
            coordinate,
            session_id=public_ids.compose(public_ids.verifier(), '-session-1'),
            workspace=self.workspace,
            executable=self.executable,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("grok-build"),
            binding_epoch=1,
        )
        DaemonConsentLedger(self.root).consent(
            coordinate,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("grok-build"),
            min_poll_seconds=1,
            max_poll_seconds=30,
            max_backoff_seconds=120,
            activation_epoch=7,
            idempotency_key=public_ids.compose(public_ids.verifier(), '-launchd-consent'),
        )
        manager = LaunchAgentManager(
            coordinate,
            installed_launcher=self.launcher,
            launch_agents_directory=self.launch_agents,
            uid=501,
            runner=self.runner,
        )

        preview = manager.preview()

        self.assertEqual(
            [
                str(self.launcher),
                "wake",
                "daemon",
                "serve",
                "--root",
                str(self.root.path),
                "--as",
                public_ids.builder('a'),
                "--harness",
                "grok-build",
                "--activation-epoch",
                "7",
            ],
            preview["plist"]["ProgramArguments"],
        )
        self.assertEqual(
            hashlib.sha256(preview["encoded"]).hexdigest(),
            preview["plist_digest"],
        )
        self.assertEqual([], self.runner.calls)

    def test_program_arguments_execute_installed_shell_launcher_directly(self) -> None:
        preview = self.manager().preview()

        completed = run_process(
            preview["plist"]["ProgramArguments"],
            "launchd fixture launcher exits",
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(0, completed.returncode, completed.stderr)

    def test_install_is_digest_exact_and_never_calls_launchctl(self) -> None:
        installed = self.manager().install()
        path = Path(installed["plist_path"])
        self.assertEqual(installed["plist_digest"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.assertEqual([], self.runner.calls)

    def test_start_refuses_missing_or_mismatched_plist_then_uses_fixed_user_vectors(self) -> None:
        manager = self.manager()
        with self.assertRaisesRegex(ProtocolRefusal, "supervisor_missing"):
            manager.start()
        self.assertEqual([], self.runner.calls)

        manager.install()
        manager.plist_path.write_bytes(b"changed\n")
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.start()
        self.assertEqual([], self.runner.calls)

        manager.plist_path.write_bytes(manager.preview()["encoded"])
        started = manager.start()
        label = manager.label
        self.assertEqual("running", started["state"])
        self.assertEqual(
            [
                ("/bin/launchctl", "print", f"gui/501/{label}"),
                ("/bin/launchctl", "bootstrap", "gui/501", str(manager.plist_path)),
                ("/bin/launchctl", "kickstart", f"gui/501/{label}"),
            ],
            self.runner.calls,
        )

    def test_start_kicks_an_already_loaded_job_without_bootstrap(self):
        manager = self.manager()
        manager.install()
        self.runner.print_returncode = 0
        self.assertEqual(manager.start()["state"], "running")
        self.assertEqual([call[1] for call in self.runner.calls], ["print", "kickstart"])
        self.runner.calls.clear()
        self.runner.print_returncode = 1
        with self.assertRaises(ProtocolRefusal):
            manager.start()
        self.assertEqual([call[1] for call in self.runner.calls], ["print"])

    def test_stop_proves_absence_or_names_what_it_saw(self) -> None:
        """WD-2 (d), ruling msg-01a08d3b03cc7509853f5e07a3219b28.

        The OLD pin here asserted state ``unknown`` under ``ok`` - the exact
        defect the 2026-09-10 dispatch measured: a stop verb that cannot say
        whether it stopped anything. The old assertion was pinning the
        defect; this amendment pins the contract instead, and on the
        pre-fix tree this test fails (the old verb booted out before
        observing and could only answer unknown).
        """

        manager = self.manager()
        manager.install()
        stopped = manager.stop()
        self.assertEqual("stopped", stopped["state"])
        self.assertEqual("wake_daemon_process_absent", stopped["reason_code"])
        self.assertEqual(113, stopped["observation"]["print_returncode"])
        self.assertNotIn("bootout", [call[1] for call in self.runner.calls])

        self.runner.print_returncode = 0
        self.runner.print_stdout = launchctl_print(4242)
        unproven = self.manager(pid_alive=lambda pid: True).stop()
        self.assertEqual("stop_unproven", unproven["state"])
        self.assertEqual("wake_daemon_stop_unproven", unproven["reason_code"])
        self.assertEqual(4242, unproven["observation"]["observed_pid"])
        self.assertIs(True, unproven["observation"]["pid_alive"])
        self.assertNotEqual("unknown", unproven["state"])

    def test_status_says_running_only_for_a_job_with_a_process(self) -> None:
        manager = self.manager()
        manager.install()
        for code, printed, state, reason in (
            (0, launchctl_print(4242), "running", None),
            (0, launchctl_print(None), "stopped", "wake_daemon_process_absent"),
            (113, "", "stopped", "wake_daemon_process_absent"),
            (5, "", "unknown", "wake_daemon_process_unknown"),
        ):
            with self.subTest(code=code, state=state):
                self.runner.print_returncode, self.runner.print_stdout = code, printed
                observed = manager.status()
                self.assertEqual((state, reason), (observed["state"], observed["reason_code"]))

    def test_remove_refuses_digest_drift_without_deleting_then_removes_exact_plist(self) -> None:
        manager = self.manager()
        installed = manager.install()
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.remove(expected_plist_digest="0" * 64)
        self.assertTrue(manager.plist_path.exists())

        manager.plist_path.write_bytes(b"changed\n")
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.remove(expected_plist_digest=installed["plist_digest"])
        self.assertTrue(manager.plist_path.exists())

        manager.plist_path.write_bytes(manager.preview()["encoded"])
        removed = manager.remove(expected_plist_digest=installed["plist_digest"])
        self.assertEqual("removed", removed["state"])
        self.assertFalse(manager.plist_path.exists())

    def test_revoke_refuses_a_symlinked_plist_without_closing_consent(self) -> None:
        manager = self.manager()
        target = self.base / "foreign.plist"
        target.write_bytes(manager.preview()["encoded"])
        manager.launch_agents_directory.mkdir(parents=True)
        manager.plist_path.symlink_to(target)

        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.revoke(idempotency_key="symlink-revoke")
        self.assertTrue(manager.plist_path.is_symlink())
        self.assertEqual(
            "active",
            DaemonConsentLedger(self.root).require_active(self.coordinate)["state"],
        )

    def test_every_digest_mismatch_refusal_names_an_action_and_the_exact_path(
        self,
    ) -> None:
        """Catches the refusal a reader cannot act on.

        AGENTS.md: every refusal names a remedy, and an unnamed one binds to
        ``{"kind": "none", "why": "no action was named for this refusal"}``.
        This code shipped with that. It is also the refusal most likely to be
        mistaken for drift: the installed plist is bound to the ABSOLUTE PATH
        of the executable that installed it, so invoking the same version from
        a different checkout composes a different plist and a different digest.
        A reader who is told only that the digest differs looks for corruption.

        The remedy must carry the plist path IN THE REFUSAL, because every verb
        that would print it - status, stop, remove - validates first and
        refuses with this same code. A remedy naming a verb that refuses is a
        remedy in shape only.
        """
        manager = self.manager()
        manager.install()
        exact = manager.preview()["encoded"]
        installed_digest = manager.preview()["plist_digest"]

        raised: list[ProtocolRefusal] = []

        manager.plist_path.write_bytes(b"changed\n")
        with self.assertRaises(ProtocolRefusal) as drifted:
            manager.start()
        raised.append(drifted.exception)
        with self.assertRaises(ProtocolRefusal) as stale:
            manager.remove(expected_plist_digest=installed_digest)
        raised.append(stale.exception)

        manager.plist_path.write_bytes(exact)
        with self.assertRaises(ProtocolRefusal) as wrong_digest:
            manager.remove(expected_plist_digest="0" * 64)
        raised.append(wrong_digest.exception)

        manager.plist_path.chmod(0o000)
        with self.assertRaises(ProtocolRefusal) as unreadable:
            manager.start()
        raised.append(unreadable.exception)
        manager.plist_path.chmod(0o600)

        manager.plist_path.unlink()
        foreign = self.base / "foreign.plist"
        foreign.write_bytes(exact)
        manager.plist_path.symlink_to(foreign)
        with self.assertRaises(ProtocolRefusal) as symlinked:
            manager.start()
        raised.append(symlinked.exception)

        self.assertEqual(
            ["wake_daemon_supervisor_digest_mismatch"] * 5,
            [failure.code for failure in raised],
        )
        for failure in raised:
            self.assertIsInstance(failure.remedy, str)
            self.assertNotEqual("", str(failure.remedy).strip())
            self.assertIn(str(manager.plist_path), str(failure.remedy))

    def test_revoke_deletes_the_exact_plist_and_reports_revoked_when_no_pid_is_observable(
        self,
    ) -> None:
        """WD-2 (d) ruling: pidless revoke -> revoked.

        The OLD pin asserted revoked state ``unknown`` when launchctl print
        answered 0 - that overclaimed nothing but also proved nothing, the
        same defect as the stop verb. With no pid observable there is no
        live process to prove, the plist is removed, and the receipt says
        revoked. Fails on the pre-fix tree, which answered unknown here.
        """

        manager = self.manager()
        manager.install()
        self.runner.print_returncode = 0
        self.runner.print_stdout = launchctl_print(None)
        revoked = manager.revoke(idempotency_key="launchd-revoke")
        self.assertEqual("revoked", revoked["state"])
        self.assertFalse(manager.plist_path.exists())
        with self.assertRaisesRegex(ProtocolRefusal, "consent_absent"):
            DaemonConsentLedger(self.root).require_active(self.coordinate)


    def test_remove_stops_the_job_first_and_keeps_the_plist_without_a_proof(self) -> None:
        check_remove_stops_first(self, self.manager, "plist_path", self.running)

    def test_a_job_that_waits_for_its_next_start_is_not_called_gone(self) -> None:
        self.runner.print_returncode, self.runner.print_stdout = 0, launchctl_print(None)
        self.assertEqual("unknown", self.manager().observe())

    def test_revoke_without_a_proof_keeps_the_plist_and_the_same_command_finishes_it(self) -> None:
        check_revoke_keeps_an_unproven_job(self, self.manager, "plist_path", self.running)

    def running(self) -> None:
        self.runner.print_returncode, self.runner.print_stdout = 0, launchctl_print(4242)


@unittest.skipUnless(sys.platform == "darwin", "launchctl is macOS")
class LaunchctlPrintOnThisMacTests(unittest.TestCase):
    """What this Mac really prints, not a spelling of it. Reads only; it makes no job of its own."""

    def test_the_parser_reads_the_number_launchctl_list_gives_a_running_job(self) -> None:
        from floati.wake_daemon_launchd import _launchctl_print_pid

        def listed() -> dict:
            shown = run_process(
                ["/bin/launchctl", "list"], "launchctl list", capture_output=True, text=True, check=True
            )
            rows = (line.split("\t") for line in shown.stdout.splitlines()[1:])
            return {row[2]: int(row[0]) for row in rows if len(row) == 3 and row[0].isdigit()}

        compared = []
        for label, pid in sorted(listed().items()):
            shown = run_process(
                ["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
                "launchctl print",
                capture_output=True,
                text=True,
                check=False,
            )
            # A job can end or start again between the two reads: compare only one that held still.
            if shown.returncode != 0 or listed().get(label) != pid:
                continue
            compared.append((label, pid, _launchctl_print_pid(shown.stdout)))
            if len(compared) == 5:
                break
        self.assertTrue(compared, "launchctl named no running job in this user's gui domain")
        self.assertEqual([pid for _, pid, _ in compared], [read for _, _, read in compared], compared)


if __name__ == "__main__":
    unittest.main()
