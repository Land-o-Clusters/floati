"""A cross-machine folder that cannot be read is never taken for an empty one.

A journal that has published once keeps a checkpoint and its seal. With either there and no checkpoint to be
had, or with something else than a folder at `cross`, the other machines' messages are unread, not absent. A folder
that never had cross-machine stays silent.
"""
from __future__ import annotations

import errno
import os
import shlex
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from floati import fixture_ids, tui, tui_render
from floati.cross_stop import board_stop
from floati.doctor import project_cross_pin_findings
from floati.inbound_hold import start_hold
from floati.registry import Registry
from floati.root import FloatiRoot
from tests import test_cross_busy_local_mail as busy
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_cross_journal import ENABLE_ONE, CrossJournal

SENTENCE = busy.SENTENCE


def published(cross: Path) -> None:
    CrossJournal(cross).create(ENABLE_ONE)


def lock_gone(cross: Path) -> None:
    published(cross)
    (cross / "journal.lock").unlink()


def checkpoint_gone(cross: Path) -> None:
    published(cross)
    (cross / "journal.commit").unlink()


def not_a_folder(cross: Path) -> None:
    cross.write_bytes(b"not a folder")


def dangling_link(cross: Path) -> None:
    cross.symlink_to(cross.with_name("no-such-folder"))


def empty_folder(cross: Path) -> None:
    cross.mkdir(mode=0o700)


UNREADABLE = (lock_gone, checkpoint_gone, not_a_folder, dangling_link)
NOTHING_TO_READ = (lambda cross: None, empty_folder, published)


def clear(cross: Path) -> None:
    if cross.is_dir() and not cross.is_symlink():
        shutil.rmtree(cross)
    else:
        cross.unlink(missing_ok=True)


class UnreadableFolderCommandTests(unittest.TestCase):
    setUp = busy.BusyFolderInboxAndQuestionTests.setUp
    send_local_mail = busy.BusyFolderInboxAndQuestionTests.send_local_mail
    inbox = busy.BusyFolderInboxAndQuestionTests.inbox
    questions = busy.BusyFolderInboxAndQuestionTests.questions

    def test_the_inbox_and_the_questions_say_what_they_could_not_read(self) -> None:
        for make in UNREADABLE:
            with self.subTest(folder=make.__name__):
                clear(self.cross)
                make(self.cross)
                for mode in (("--peek",), ("--session", "sess-blue")):
                    code, status, evidence, _ = self.inbox(*mode)
                    self.assertEqual((35, "degraded"), (code, status), (mode, evidence))
                    self.assertEqual(SENTENCE, evidence["remote_pending"]["copy"])
                code, status, evidence, _ = self.questions()
                self.assertEqual((35, "degraded", SENTENCE),
                                 (code, status, evidence.get("remote_pending", {}).get("copy")), evidence)

    def test_local_mail_is_still_shown_from_beside_an_unreadable_folder(self) -> None:
        self.send_local_mail()
        for make in UNREADABLE:
            with self.subTest(folder=make.__name__):
                clear(self.cross)
                make(self.cross)
                code, status, evidence, _ = self.inbox("--peek")
                self.assertEqual((0, "ok", 1), (code, status, len(evidence["messages"])), evidence)
                self.assertEqual(SENTENCE, evidence.get("remote_pending", {}).get("copy"), evidence)

    def test_a_folder_that_never_had_a_message_to_hide_stays_silent(self) -> None:
        for number, make in enumerate(NOTHING_TO_READ):
            with self.subTest(number=number):
                clear(self.cross)
                make(self.cross)
                code, status, evidence, _ = self.inbox("--peek")
                self.assertEqual((31, "intentional_silence"), (code, status), evidence)
                code, status, listed, _ = self.questions()
                self.assertEqual((0, "ok"), (code, status), listed)
                self.assertFalse({"remote_pending"} & (set(evidence) | set(listed)))


class UnreadableFolderDoctorAndBoardTests(unittest.TestCase):
    NAMED = "Floati could not read the cross-machine folder. Messages from other machines may be waiting."

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = FloatiRoot.open_direct_home(Path(temporary.name) / "my-fleet", create=True)
        Registry(self.root).register(fixture_ids.builder("a"), "claude")
        self.cross = self.root.tenant_home / "cross"
        self.command = shlex.join(["floati", "cross", "status", "--root", str(self.root.tenant_home)])

    def seen(self):
        findings = [row for row in project_cross_pin_findings(self.root)]
        return findings, tui_render.render_plain_dump(tui.model_from_root(self.root), 300)

    def test_doctor_and_the_board_name_a_folder_that_cannot_be_read(self) -> None:
        for make in UNREADABLE:
            with self.subTest(folder=make.__name__):
                clear(self.cross)
                make(self.cross)
                findings, board = self.seen()
                if make is dangling_link:  # Doctor always named this one, as a record it could not read.
                    self.assertEqual(["cross_pin_mismatch_unknown"], [row["code"] for row in findings])
                else:
                    self.assertEqual([("cross_folder_unreadable", "warning", str(self.cross))],
                                     [(row["code"], row["severity"], row["subject"]) for row in findings])
                    self.assertIn(self.NAMED, findings[0]["detail"])
                    self.assertIn(self.command, findings[0]["remediation"])
                self.assertIn(self.NAMED, board)
                self.assertIn(self.command, board)

    def test_the_board_names_a_link_to_a_folder(self) -> None:
        # The inbox does not follow it either, so its messages stay unread.
        for make in (published, empty_folder):
            with self.subTest(folder=make.__name__):
                clear(self.cross)
                elsewhere = self.cross.with_name("elsewhere-" + make.__name__)
                make(elsewhere)
                self.cross.symlink_to(elsewhere)
                self.assertIn(self.NAMED, self.seen()[1])

    def test_the_board_names_a_folder_that_it_may_not_look_at(self) -> None:
        look = os.lstat

        def denied(path, *args, **kwargs):
            if Path(path) == self.cross:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return look(path, *args, **kwargs)

        with mock.patch("floati.cross_stop.os.lstat", denied):
            self.assertIn(self.NAMED, board_stop(self.root))

    def test_a_folder_without_anything_to_hide_is_not_named(self) -> None:
        def only_a_lock(cross: Path) -> None:
            empty_folder(cross)
            (cross / "journal.lock").touch(mode=0o600)

        for number, make in enumerate((*NOTHING_TO_READ, only_a_lock)):
            with self.subTest(number=number):
                clear(self.cross)
                make(self.cross)
                findings, board = self.seen()
                self.assertEqual([], findings)
                self.assertNotIn(self.NAMED, board)


class UnreadableFolderHoldListTests(unittest.TestCase):
    setUp = busy.BusyFolderHoldListTests.setUp
    show = busy.BusyFolderHoldListTests.show

    def test_both_hold_lists_say_what_they_could_not_read(self) -> None:
        root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        node = fixture_ids.builder("a")
        Registry(root).register(node, "claude")
        start_hold(root, node, "review first", "unreadable-hold")
        cross = root.tenant_home / "cross"
        for make in (lock_gone, not_a_folder):
            clear(cross)
            make(cross)
            for command, code, record, _ in self.show(root, node):
                with self.subTest(folder=make.__name__, command=command):
                    self.assertEqual((35, "degraded"), (code, record["status"]), record)
                    self.assertEqual(SENTENCE, record["evidence"].get("remote_pending", {}).get("copy"), record)


if __name__ == "__main__":
    unittest.main()
