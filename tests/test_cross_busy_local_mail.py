"""Local mail decides: a busy cross-machine folder never hides or delays what can be read locally.

With something local to show, the other machines' part gets the ledger's own second and a failure is only noted.
With nothing local, it gets 8 seconds and a failure is degraded, so it never looks like an empty list.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from floati import fixture_ids
from floati.inbound_hold import start_hold
from floati.registry import Registry
from floati.root import FloatiRoot
from tests import busy_cross_journal, test_net_ask_1, test_net_hold_inbound_1
from tests.private_artifacts import require_private_artifact
from tests.temp_roots import REAL_TEMP_ROOT

REPOSITORY_ROOT = Path(__file__).parents[1]
SENTENCE = "Floati could not read messages from other machines just now. Run the same command again."
# Between the ledger's own second and the 8 second wait, with room for a loaded machine's process starts.
PROMPT = 6.0
WAITED = 7.5


def timed(call):
    began = time.monotonic()
    result = call()
    return result, time.monotonic() - began


class BusyFolderInboxAndQuestionTests(unittest.TestCase):
    """The real commands, red sending to blue, while another process holds blue's cross journal."""

    def setUp(self) -> None:
        self.fleet = test_net_ask_1.NetAsk1Tests()
        self.fleet.setUp()
        self.addCleanup(self.fleet.doCleanups)
        self.cross = self.fleet.fleet / "cross"

    def send_local_mail(self) -> None:
        sent, artifact = self.fleet.invoke(
            "send", "--root", str(self.fleet.fleet), "--from", "red", "--to", "blue", "--repo", "floati",
            "--sha", self.fleet.sha, "--repository", str(self.fleet.repository), "--doc", "note.md",
            "--note", "local mail")
        self.assertEqual(0, sent.returncode, artifact)

    def inbox(self, *mode):
        (completed, artifact), seconds = timed(lambda: self.fleet.invoke(
            "inbox", "--root", str(self.fleet.fleet), "--as", "blue", *mode))
        return completed.returncode, artifact["status"], artifact["evidence"], seconds

    def test_local_mail_is_ok_and_prompt_on_a_peek_and_on_a_drain(self) -> None:
        self.send_local_mail()
        with busy_cross_journal.held(self.cross):
            for mode in (("--peek",), ("--session", "sess-blue")):  # The peek first: the drain acknowledges it.
                with self.subTest(mode=mode[0]):
                    code, status, evidence, seconds = self.inbox(*mode)
                    self.assertEqual((0, "ok"), (code, status), evidence)
                    self.assertEqual(["local mail"], [row["note"] for row in evidence["messages"]])
                    self.assertEqual(("ledger_lock_timeout", SENTENCE),
                                     (evidence["remote_pending"]["code"], evidence["remote_pending"]["copy"]))
                    self.assertLess(seconds, PROMPT)

    def test_with_no_local_mail_the_read_waits_and_is_degraded(self) -> None:
        with busy_cross_journal.held(self.cross):
            for mode in (("--peek",), ("--session", "sess-blue")):
                with self.subTest(mode=mode[0]):
                    code, status, evidence, seconds = self.inbox(*mode)
                    self.assertEqual((35, "degraded", []), (code, status, evidence["messages"]), evidence)
                    self.assertEqual(SENTENCE, evidence["remote_pending"]["copy"])
                    self.assertGreaterEqual(seconds, WAITED)

    def test_mail_that_arrives_during_the_wait_is_shown_by_that_read(self) -> None:
        # The journal stays held: the read of the other machines' messages fails. Or it opens after 5 s: it works.
        for shared_after in (None, 5.0):
            for mode in (("--session", "sess-blue"), ("--peek",)):
                self.inbox("--session", "sess-blue")  # Each case starts with nothing to show.
                with self.subTest(mode=mode[0], shared_after=shared_after),\
                        busy_cross_journal.held(self.cross, shared_after=shared_after):
                    began = time.monotonic()
                    reading = self.fleet.spawn("inbox", "--root", str(self.fleet.fleet), "--as", "blue", *mode)
                    time.sleep(3)  # Past the first local read, well inside the wait.
                    self.send_local_mail()
                    artifact = self.fleet.finish(reading)
                    self.assertGreaterEqual(time.monotonic() - began, 4.0, "the mail did not arrive during a wait")
                    self.assertEqual((0, "ok"), (reading.returncode, artifact["status"]), artifact)
                    self.assertIn("local mail", [row["note"] for row in artifact["evidence"]["messages"]])
                    self.assertEqual(shared_after is None, "remote_pending" in artifact["evidence"], artifact)

    def test_the_stop_bridge_delivers_mail_that_arrived_during_the_wait(self) -> None:
        require_private_artifact(self, "hooks/stop-hook-bridge.py")
        environment = dict(self.fleet.environment(), PYTHONPATH=str(REPOSITORY_ROOT), HOOK_ROOT=str(self.fleet.fleet),
                           HOOK_NODE="blue", HOOK_SESSION="blue-hook-session")
        with busy_cross_journal.held(self.cross):
            with subprocess.Popen([sys.executable, str(REPOSITORY_ROOT / "hooks" / "stop-hook-bridge.py")],
                                  cwd=str(REPOSITORY_ROOT), env=environment, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as bridge:
                time.sleep(3)
                self.send_local_mail()
                printed, errors = bridge.communicate(timeout=60)
        self.assertIn("local mail", printed, errors)
        self.assertNotIn("cannot read the bus", printed)

    def questions(self):
        (completed, artifact), seconds = timed(lambda: self.fleet.invoke(
            "node", "questions", "--root", str(self.fleet.fleet), "--as", "blue"))
        return completed.returncode, artifact["status"], artifact["evidence"], seconds

    def test_a_local_question_is_listed_at_once(self) -> None:
        asking = self.fleet.spawn(*self.fleet.question_argv(note="local question", key="busy-question", wait=60))
        self.fleet.wait_for_question(asking)
        self.fleet.reap(asking)
        with busy_cross_journal.held(self.cross):
            code, status, evidence, seconds = self.questions()
        self.assertEqual((0, "ok"), (code, status), evidence)
        self.assertEqual(["local question"], [row["note"] for row in evidence["questions"]])
        self.assertEqual(SENTENCE, evidence["remote_pending"]["copy"])
        self.assertLess(seconds, PROMPT)

    def test_with_no_local_question_an_unread_list_is_degraded(self) -> None:
        with busy_cross_journal.held(self.cross):
            code, status, evidence, seconds = self.questions()
        self.assertEqual((35, "degraded", []), (code, status, evidence["questions"]), evidence)
        self.assertEqual(SENTENCE, evidence["remote_pending"]["copy"])
        self.assertGreaterEqual(seconds, WAITED)


class BusyFolderHoldListTests(unittest.TestCase):
    """Both commands that print an inbound hold's list."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)

    def show(self, root, node):
        """`(command, exit code, record, seconds)` for each of the two commands."""
        for command in (("floati", "hold", "inbound", "show"), ("floati.inbound_hold", "show")):
            completed, seconds = timed(lambda: subprocess.run(
                [sys.executable, "-B", "-m", *command, "--root", str(root.path), "--node", node],
                cwd=str(REPOSITORY_ROOT), capture_output=True, text=True, timeout=60))
            yield command[0], completed.returncode, json.loads(completed.stdout), seconds

    def test_a_local_held_item_is_listed_at_once(self) -> None:
        scenario = test_net_hold_inbound_1.Scenario(self.base, "held")
        with busy_cross_journal.held(scenario.root.tenant_home / "cross"):
            for command, code, record, seconds in self.show(scenario.root, scenario.node):
                with self.subTest(command=command):
                    self.assertEqual((0, "ok"), (code, record["status"]), record)
                    self.assertEqual([scenario.held["id"]],
                                     [row["message_id"] for row in record["evidence"]["awaiting_decision"]])
                    self.assertEqual(SENTENCE, record["evidence"]["remote_pending"]["copy"])
                    self.assertLess(seconds, PROMPT)

    def test_with_no_local_item_an_unread_list_is_degraded(self) -> None:
        root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        node = fixture_ids.builder("a")
        Registry(root).register(node, "claude")
        start_hold(root, node, "review first", "busy-hold")
        with busy_cross_journal.held(root.tenant_home / "cross"):
            for command, code, record, seconds in self.show(root, node):
                with self.subTest(command=command):
                    self.assertEqual((35, "degraded"), (code, record["status"]), record)
                    self.assertEqual(1, len(record["evidence"]["holds"]))
                    self.assertEqual([], record["evidence"]["awaiting_decision"])
                    self.assertEqual(SENTENCE, record["evidence"]["remote_pending"]["copy"])
                    self.assertGreaterEqual(seconds, WAITED)


if __name__ == "__main__":
    unittest.main()
