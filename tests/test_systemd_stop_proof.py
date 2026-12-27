"""One systemd stop proof for `wake daemon stop` and `uninstall`, and the same reading of the answer in `cross disable`.

Every answer below is what `systemctl --user is-active` really gave: systemd 255 (255.4-1ubuntu8.18), 24 December 2026,
transient units on an Ubuntu 24.04 machine. A unit that is still stopping ends with 3, exactly like one that is stopped.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from floati import cross_unit, uninstall
from floati import wake_daemon_launchd as launchd
from floati import wake_daemon_systemd as systemd
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT

ACTIVE = (0, "active\n")
STOPPING = (3, "deactivating\n")  # It ignored SIGTERM: its process still ran.
RESTARTING = (3, "activating\n")  # It had failed and waited for RestartSec; it has no process then.
FAILED = (3, "failed\n")
INACTIVE = (3, "inactive\n")
NOT_LOADED = (4, "inactive\n")
NO_MANAGER = (1, "")  # "Failed to connect to bus: No such file or directory" on stderr.

# Each script is what the two questions answer, in order; the last answer repeats: is-active, then MainPID.
UNPROVEN = (
    ("the manager never answers", [(NO_MANAGER, None)], set()),
    ("a failure that goes on", [(ACTIVE, 11), (NO_MANAGER, None)], set()),
    ("still stopping", [(ACTIVE, 11), (STOPPING, 11)], {11}),
    ("already stopping when it is asked", [(STOPPING, 11)], {11}),
    ("a restart that goes on", [(RESTARTING, 0)], set()),
    ("the unit stays active", [(ACTIVE, 0)], set()),
    ("the process outlives its unit", [(ACTIVE, 11), (INACTIVE, 0)], {11}),
    ("a new process outlives its unit", [(ACTIVE, 11), (ACTIVE, 12), (INACTIVE, 0)], {12}),
)
PROVEN = (
    ("inactive before the stop", [(INACTIVE, 0)], set()),
    ("failed before the stop", [(FAILED, 0)], set()),
    ("not loaded", [(NOT_LOADED, 0)], set()),
    ("gone at once", [(ACTIVE, 11), (INACTIVE, 0)], set()),
    ("killed by systemd", [(ACTIVE, 11), (STOPPING, 11), (FAILED, 0)], set()),
    ("one failure, then gone", [(ACTIVE, 11), (NO_MANAGER, None), (NOT_LOADED, 0)], set()),
    ("stopped between two restarts", [(RESTARTING, 0), (NOT_LOADED, 0)], set()),
)


class Scripted:
    def __init__(self, answers):
        self.answers, self.verbs, self.pid = list(answers), [], None

    def __call__(self, argv):
        verb = argv[2]
        self.verbs.append(verb)
        code, out = 0, ""
        if verb == "is-active":
            (code, out), self.pid = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        elif verb == "show":
            code, out = (1, "") if self.pid is None else (0, f"{self.pid}\n")
        return subprocess.CompletedProcess(argv, code, out, "")


def manager(runner, live=frozenset()):
    return mock.Mock(unit_name="test.service", _systemctl=runner, _pid_alive=live.__contains__,
                     _resolve_systemctl_executable=lambda: "systemctl",
                     _artifact=lambda preview, state, *args, **kwargs: state)


def wake_stop(runner, live):
    return systemd.SystemdUserUnitManager.stop(manager(runner, live)) == "stopped"


def uninstall_stop(runner, live):
    item = {"path": "unused", "label": "test.service", "supervisor": "systemd"}
    return uninstall._prove_wake_supervisor(item, uid=501, supervisor_runner=runner, systemctl_locator=lambda: "systemctl",
                                            pid_alive=live.__contains__)["stopped"]


class SystemdStopProofTests(unittest.TestCase):
    STOPS = (("wake daemon stop", wake_stop), ("uninstall", uninstall_stop))

    def check(self, cases, proven):
        with mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.3):
            for case, script, live in cases:
                for name, stop in self.STOPS:
                    with self.subTest(case=case, stop=name):
                        self.assertIs(proven, stop(Scripted(script), live))

    def test_without_a_proof_the_stop_is_unproven(self) -> None:
        self.check(UNPROVEN, False)

    def test_a_clear_answer_and_no_process_left_is_a_proof(self) -> None:
        self.check(PROVEN, True)

    def test_a_unit_that_did_not_answer_is_still_asked_to_stop_and_a_stopped_one_is_not(self) -> None:
        for name, stop in self.STOPS:
            with self.subTest(stop=name), mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.3):
                runner = Scripted([(NO_MANAGER, None), (NOT_LOADED, 0)])
                self.assertIs(True, stop(runner, set()))
                self.assertIn("stop", runner.verbs)
                runner = Scripted([(INACTIVE, 0)])
                self.assertIs(True, stop(runner, set()))
                self.assertEqual(["is-active"], runner.verbs)

    def test_a_stop_that_does_not_come_back_in_time_is_unproven_not_refused(self) -> None:
        def runner(argv):
            if argv[2] == "stop":
                raise ProtocolRefusal("wake_daemon_systemctl_unavailable", "systemctl result is unknown")
            return subprocess.CompletedProcess(argv, *((0, "active\n") if argv[2] == "is-active" else (0, "11\n")), "")

        with mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.2):
            self.assertEqual("stop_unproven", systemd.SystemdUserUnitManager.stop(manager(runner, {11})))

    def test_the_refused_proof_names_what_was_missing(self) -> None:
        item = {"path": "unused", "label": "test.service", "supervisor": "systemd"}
        for script, live, named in (([(NO_MANAGER, None)], set(), "service_state_unknown"),
                                    ([(ACTIVE, 0)], set(), "service_still_listed"),
                                    ([(ACTIVE, 11), (STOPPING, 11)], {11}, "process_still_alive")):
            with self.subTest(named=named), mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.2):
                proof = uninstall._prove_wake_supervisor(item, uid=501, supervisor_runner=Scripted(script),
                                                         systemctl_locator=lambda: "systemctl", pid_alive=live.__contains__)
                self.assertEqual((False, named), (proof["stopped"], proof["proof"]))

    def test_status_calls_only_a_clear_answer_stopped(self) -> None:
        for answer, state in ((ACTIVE, "running"), (INACTIVE, "stopped"), (FAILED, "stopped"), (NOT_LOADED, "stopped"),
                              (STOPPING, "unknown"), (RESTARTING, "unknown"), (NO_MANAGER, "unknown")):
            with self.subTest(answer=answer):
                asked = manager(Scripted([(answer, 0)]))
                asked.observe = lambda: systemd.SystemdUserUnitManager.observe(asked)
                self.assertEqual(state, systemd.SystemdUserUnitManager.status(asked))

    def test_cross_disable_keeps_the_unit_file_without_a_clear_answer(self) -> None:
        for answer, gone in ((INACTIVE, True), (FAILED, True), (NOT_LOADED, True), (ACTIVE, False), (STOPPING, False),
                             (RESTARTING, False), (NO_MANAGER, False)):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as folder:
                scripted = Scripted([(answer, 0)])

                def runner(argv):
                    if "LoadState" in argv:
                        return subprocess.CompletedProcess(argv, 0, "not-found\n", "")
                    return scripted(argv)

                unit = cross_unit.ListenerUnit("systemd-user", "test.service", folder, runner=runner, systemctl="systemctl")
                Path(unit.path).write_bytes(b"unit")
                self.assertIs(gone, unit.remove())
                self.assertIs(gone, not unit.path.exists())


if __name__ == "__main__":
    unittest.main()
