"""One launchd stop proof for `wake daemon stop`, `uninstall` and `cross disable`.

Only exit 113 of `launchctl print` says the job is gone, and every process number seen from the first question
to the last must be gone too.
"""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from floati import cross_unit, uninstall
from floati import wake_daemon_launchd as launchd
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_wake_daemon_launchd import launchctl_print

# Each script is what `launchctl print` answers, in order; the last answer repeats. A number above 0 is a job
# with that process, 0 a loaded job without one, a negative number that exit code.
GONE = -113
UNPROVEN = (
    ("the first question fails", [-5], {11}),
    ("a failure that goes on", [11, -5], set()),
    ("a process appears after a jobless start", [0, 12, -5], {12}),
    ("a new process before the failure", [11, 12, -5], {12}),
    ("a new process outlives its job", [11, 12, GONE], {12}),
    ("the first process outlives its job", [11, 12, GONE], {11}),
    ("the job stays listed", [11], set()),
)
PROVEN = (
    ("gone before the stop", [GONE], set()),
    ("gone at once", [11, GONE], set()),
    ("one failure, then gone", [11, -5, GONE], set()),
    ("a late proof", [11, 11, 0, GONE], set()),
    ("a loaded job without a process", [0, GONE], set()),
)


class Scripted:
    def __init__(self, answers):
        self.answers, self.verbs = list(answers), []

    def __call__(self, argv):
        self.verbs.append(argv[1])
        if argv[1] != "print":
            return subprocess.CompletedProcess(argv, 0, "", "")
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer < 0:
            return subprocess.CompletedProcess(argv, -answer, "", "error")
        return subprocess.CompletedProcess(argv, 0, launchctl_print(answer or None), "")


def wake_stop(runner, live):
    manager = mock.Mock(domain="gui/501", label="test", _launchctl=runner, _pid_alive=live.__contains__,
                        _artifact=lambda preview, state, *args, **kwargs: state)
    return launchd.LaunchAgentManager.stop(manager) == "stopped"


def uninstall_stop(runner, live):
    item = {"path": "unused", "label": "test", "supervisor": "launchd"}
    return uninstall._prove_wake_supervisor(item, uid=501, supervisor_runner=runner, systemctl_locator=None,
                                            pid_alive=live.__contains__)["stopped"]


def cross_disable(runner, live):
    with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as folder:
        unit = cross_unit.ListenerUnit("launchd", "test", folder, runner=runner, pid_alive=live.__contains__)
        unit.path.write_bytes(b"unit")
        removed = unit.remove()
        # The file goes only with a proof.
        assert unit.path.exists() != removed, (removed, unit.path.exists())
        return removed


class LaunchdStopProofTests(unittest.TestCase):
    STOPS = (("wake daemon stop", wake_stop), ("uninstall", uninstall_stop), ("cross disable", cross_disable))

    def check(self, cases, proven):
        with mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.3):
            for case, script, live in cases:
                for name, stop in self.STOPS:
                    with self.subTest(case=case, stop=name):
                        self.assertIs(proven, stop(Scripted(script), live))

    def test_without_a_proof_the_stop_is_unproven(self) -> None:
        self.check(UNPROVEN, False)

    def test_exit_113_and_no_process_left_is_a_proof(self) -> None:
        self.check(PROVEN, True)

    def test_a_job_that_did_not_answer_is_still_asked_to_stop(self) -> None:
        for name, stop in self.STOPS:
            with self.subTest(stop=name), mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.3):
                runner = Scripted([-5, GONE])
                self.assertIs(True, stop(runner, set()))
                self.assertIn("bootout", runner.verbs)


class UninstallKeepsTheFileTests(unittest.TestCase):
    """The proof `uninstall` refuses on. It removes supervisor files only after every one of them is proven."""

    def test_the_refused_proof_names_what_was_missing(self) -> None:
        item = {"path": "unused", "label": "test", "supervisor": "launchd"}
        for script, live, named in (([-5], set(), "service_state_unknown"), ([11], set(), "service_still_listed"),
                                    ([11, GONE], {11}, "process_still_alive")):
            with self.subTest(named=named), mock.patch.object(launchd, "STOP_PROOF_SECONDS", 0.2):
                proof = uninstall._prove_wake_supervisor(item, uid=501, supervisor_runner=Scripted(script),
                                                         systemctl_locator=None, pid_alive=live.__contains__)
                self.assertEqual((False, named), (proof["stopped"], proof["proof"]))


if __name__ == "__main__":
    unittest.main()
