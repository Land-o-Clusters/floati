"""Waiting commands and the board in a real terminal: keys do what they say and the terminal comes back."""
from __future__ import annotations

import fcntl
import io
import json
import os
from pathlib import Path
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest

from floati.registry import Registry
from floati.root import FloatiRoot
from tests.banked_sha_fixture import banked_send_repository
from tests.temp_roots import REAL_TEMP_ROOT

REPOSITORY = Path(__file__).resolve().parents[1]


class TerminalTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        for node in ("red", "blue"):
            Registry(self.root).register(node, "Codex")
        # A background test runner may hand Ctrl-C down ignored.
        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler))

    def test_an_interrupted_ask_says_so_and_keeps_the_question_open(self) -> None:
        repository, sha = banked_send_repository(self.base)
        argv = [sys.executable, "-B", "-m", "floati", "ask", "--root", str(self.root.path), "--from", "red", "--to", "blue",
                "--repo", "demo", "--sha", sha, "--repository", str(repository), "--doc", "note.md", "--note", "why",
                "--session", "s", "--idempotency-key", "k", "--wait-seconds", "60"]
        child = subprocess.Popen(argv, cwd=REPOSITORY, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(child.kill)
        events = self.root.path / "events.jsonl"
        deadline = time.monotonic() + 30
        while not (events.exists() and "ask_question" in events.read_text()) and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.5)
        child.send_signal(signal.SIGINT)
        output, errors = child.communicate(timeout=30)
        self.assertNotIn("Traceback", errors)
        self.assertEqual("ask_wait_cancelled", json.loads(output)["evidence"]["code"])
        self.assertNotIn("ask_timeout", events.read_text(), "the other node must still see the question")

    def board(self, *steps) -> tuple:
        """Drive a real board in a real terminal; each step waits for a text and then presses a key."""
        pid, terminal = pty.fork()
        if pid == 0:
            os.chdir(REPOSITORY)
            os.execve(sys.executable, [sys.executable, "-B", "-m", "floati", "board", "--root", str(self.root.path),
                                       "--session", "s"], dict(os.environ, TERM="xterm-256color"))
        self.addCleanup(os.close, terminal)
        fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        seen, fresh, waiting, status = b"", b"", list(steps), None
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and status is None:
            if select.select([terminal], [], [], 0.1)[0]:
                try:
                    chunk = os.read(terminal, 65536)
                    seen, fresh = seen + chunk, fresh + chunk
                except OSError:
                    time.sleep(0.1)
            if waiting and waiting[0][0] in fresh:
                key = waiting.pop(0)[1]
                key() if callable(key) else os.write(terminal, key)
                fresh = b""
            done, code = os.waitpid(pid, os.WNOHANG)
            if done:
                status = os.waitstatus_to_exitcode(code) if hasattr(os, "waitstatus_to_exitcode") else os.WEXITSTATUS(code)
        if status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        self.assertEqual([], waiting, seen[-600:])
        self.assertEqual(0, status, seen[-600:])
        self.assertNotIn(b"Traceback", seen)
        self.assertGreater(seen.rfind(b"\x1b[?1049l"), seen.rfind(b"\x1b[?1049h"))
        return seen

    def test_ctrl_c_leaves_the_board_and_puts_the_terminal_back(self) -> None:
        self.board((b"quit", b"\x03"))

    def test_ctrl_c_wakes_a_board_that_is_about_to_sleep(self):
        from floati.tui import _BoardResizeWakeup

        self.addCleanup(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, lambda *_: None))
        wakeup = _BoardResizeWakeup()
        wakeup.install()
        self.addCleanup(wakeup.close)
        os.kill(os.getpid(), signal.SIGINT)
        self.assertTrue(select.select([wakeup.read_descriptor], [], [], 5)[0], "the board would sleep on")
        wakeup.close()
        self.assertEqual(-1, signal.set_wakeup_fd(-1), "the board must give the signals back")

    def test_escape_does_not_stop_the_keys_after_it(self) -> None:
        self.board((b"quit", b"\x1b"), (b"", b"\r"), (b"quit", b"q"))

    def mail(self, key="one"):
        from floati.events import EventLog

        EventLog(self.root).send("blue", "red", "demo", "a" * 40, "note.md", "not shown to red yet", idempotency_key=key)

    def test_mail_that_arrives_on_an_open_board_leaves_the_keys_alive(self):
        self.board((b"quit", self.mail), (b"quit", lambda: time.sleep(1)), (b"", b"q"))

    def test_escape_with_waiting_mail_leaves_the_keys_alive(self):
        self.mail()
        self.board((b"quit", b"\x1b"), (b"", b"\r"), (b"quit", b"q"))

    def test_loading_the_board_does_not_wake_it(self):
        from floati.tui import BoardFilesystemWakeup, model_from_root

        self.mail()
        model_from_root(self.root)
        source = BoardFilesystemWakeup(self.root.path)
        self.addCleanup(source.close)
        model_from_root(self.root)
        self.assertEqual([], select.select([source.fileno()], [], [], 0.5)[0], "each load would start the next one")
        self.mail("two")
        self.assertTrue(select.select([source.fileno()], [], [], 5)[0])
        self.assertTrue(source.drain(), "new mail must still wake the board")

    def test_a_fleet_that_never_rests_cannot_lock_the_keys_out(self):
        from unittest import mock
        from floati.tui import model_from_root, run_board

        model, loads = model_from_root(self.root), []
        keys, typed = os.pipe()
        changes, changed = os.pipe()
        for descriptor in (keys, typed, changes, changed):
            self.addCleanup(os.close, descriptor)
        os.write(typed, b"q")
        os.write(changed, b"always one more")

        class Restless:
            fileno = staticmethod(lambda: changes)
            drain = staticmethod(lambda: True)

        class Terminal(io.StringIO):
            isatty = staticmethod(lambda: True)
            fileno = staticmethod(lambda: keys)

        def load():
            loads.append(1)
            self.assertLess(len(loads), 20, "q was never read")
            return model

        stream = Terminal()
        with mock.patch.dict(os.environ, {"TERM": "xterm-256color"}), mock.patch("floati.tui.termios.tcgetattr", return_value=[]),\
                mock.patch("floati.tui.termios.tcsetattr"), mock.patch("floati.tui.tty.setcbreak"):
            self.assertEqual(0, run_board(model_loader=load, model_wakeup=Restless(), input_stream=stream, output_stream=stream,
                                          terminal_response=b"\x1b[?1;2c"))

    def test_a_refused_acknowledgment_is_explained_and_the_board_stays(self) -> None:
        self.mail()
        from floati.tui import model_from_root

        shown = [node["node_id"] for node in model_from_root(self.root).nodes]
        down = [(b"quit", b"j")] * shown.index("red")
        seen = self.board(*down, (b"quit", b"a"), (b"delivered", b"x"), (b"quit", b"q"))
        self.assertIn(b"Not acknowledged for red", seen)


if __name__ == "__main__":
    unittest.main()
