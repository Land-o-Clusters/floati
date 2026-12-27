"""Fixture coverage for the ceremony, whose entry points are new."""

import hashlib
import json
import unittest

from floati.errors import ProtocolRefusal


CEREMONY = bytes(range(16))
DESC_S = dict(v=5, enable_id="aa" * 16, label_hint="desk",
              lan=["192.0.2.10:47210"], salt="5a" * 16, ssh_launcher="/usr/local/bin/floati")
DESC_T = dict(v=5, enable_id="bb" * 16, label_hint="laptop",
              lan=[], salt="a5" * 16, ssh_launcher="/opt/floati/scripts/floati")


class PairVectorsTests(unittest.TestCase):
    def test_frozen_pairing_bytes(self):
        from floati import cross_pair_codes as codes

        left = codes.Contribution(b"floati-vector-cert-S", codes.descriptor_digest(DESC_S), b"\x11" * 32)
        right = codes.Contribution(b"floati-vector-cert-T", codes.descriptor_digest(DESC_T), b"\x22" * 32)
        transcript = codes.transcript(CEREMONY, left, right)
        public = codes.comparisons(CEREMONY, left, right)
        root = codes.gate_root(public.t, b"\x33" * 32, b"\x44" * 32)
        vectors = (
            ("desc_S", left.descriptor_digest.hex(), "71c021ee89fb478fc00c6ca934ab32e6dc2d9435caf075527e4bb5e882b7cf95"),
            ("desc_T", right.descriptor_digest.hex(), "b5024db2c3bb12ec1b04ee3e4c5751d78ebec741a1da7874ba343ecb7c629f7a"),
            ("c", codes.commitment(CEREMONY, left).hex(), "86a4915239afe17dc20285b9578812ac1414abe1b8f4367cc9fac3b62d6e0af0"),
            ("transcript", transcript.hex(),
             "0000000e666c6f6174692d706169722d763300000001030000000153000000015400000010000102030405060708090a0b0c0d0e0f0000000113000000011300"
             "000014666c6f6174692d766563746f722d636572742d530000002071c021ee89fb478fc00c6ca934ab32e6dc2d9435caf075527e4bb5e882b7cf950000002011"
             "1111111111111111111111111111111111111111111111111111111111111100000014666c6f6174692d766563746f722d636572742d5400000020b5024db2c3"
             "bb12ec1b04ee3e4c5751d78ebec741a1da7874ba343ecb7c629f7a000000202222222222222222222222222222222222222222222222222222222222222222"),
            ("t", public.t.hex(), "ced5c3d4c46569f3b1ef4083d7f034a12df62ef02cc0fc22809dc44a17d22247"),
            ("A", public.code_a, "3SGC18K5"), ("display A", public.display_a, "3SGC-18K5"),
            ("B", public.code_b, "RHFK"), ("tag", public.tag, "000G"),
            ("pair_id", public.pair_id, "6e5adfd61c91fc7e638d59c5355fde1e"),
            ("G", root.hex(), "cdececad71a9e602f6d6b8486c1c91a1c99d47707673d5f7b314a4075b42ce8c"),
            ("kc_S", codes.confirmation(root, "S", public.t).hex(), "a6f971d002147c876a482c2f5a93b1a8d68ef99160c472c820df64af3c3afffd"),
            ("kc_T", codes.confirmation(root, "T", public.t).hex(), "c8bceb21fc87c6b3a98470ea44ae63bdc822cba63e1f34e1b68074567741b767"),
            ("receipt", codes.receipt_digest(public.t).hex(), "7e3174fa540286e6ed42a34bd63b3a0a9a7472b15c6250181910c41f8efe2ba4"),
            ("panel", codes.panel_digest("pair-show-v1", public.t), "b10096fc55a176d74f5b8870d76d7ca7c892690da7c1c3102ea87e4c1e09dc03"),
        )
        for name, actual, expected in vectors:
            with self.subTest(name=name):
                self.assertEqual(expected, actual)
        leading = codes.comparisons(bytes.fromhex("000102030405060708090a0b0000002e"), left, right)
        self.assertEqual(("04V63KQH", "04V6-3KQH", "Q6Y4"), (leading.code_a, leading.display_a, leading.code_b))
        from dataclasses import replace

        self.assertNotEqual(public.t, codes.comparisons(bytes(16), left, right).t)
        for role, part in (("S", left), ("T", right)):
            for name in ("leaf", "descriptor_digest", "nonce"):
                with self.subTest(role=role, field=name):
                    original = getattr(part, name)
                    changed = replace(part, **{name: bytes([original[0] ^ 1]) + original[1:]})
                    args = (changed, right) if role == "S" else (left, changed)
                    self.assertNotEqual(public.t, codes.comparisons(CEREMONY, *args).t)
        for s, t in ((b"0" * 32, b"\x44" * 32), (b"\x33" * 32, b"0" * 32)):
            self.assertNotEqual(root, codes.gate_root(public.t, s, t))

    def test_original_ascii_boundary_and_comparison_width(self):
        from floati.cross_pair_codes import comparison_bytes

        for entry, role, expected in (
            ("04v6 3kqh", "T", "013661cef1"), ("04V6-3KQH", "T", "013661cef1"),
            ("O4V6-3KQH", "T", "013661cef1"), ("04V63KQU", "T", None), ("04V63KQ", "T", None),
            ("O4v6-3kqh", "T", "013661cef1"), ("rH-fk", "S", "0c45f3"),
            ("o i-L 1", "S", "000421"), ("0000", "S", "000000"),
            ("04v6-3\u212aqh", "T", None), ("3\u017fgc18k5", "T", None),
            ("RH\u017fK", "S", None), ("RH\u00a0FK", "S", None), ("RH\tFK", "S", None),
            ("RHFK", "T", None), ("04V63KQH", "S", None), ("RHfU", "S", None),
        ):
            with self.subTest(entry=entry, role=role):
                actual = comparison_bytes(entry, role)
                self.assertEqual(expected, None if actual is None else actual.hex())


class PairPanelsTests(unittest.TestCase):
    def test_ssh_relay_forwards_only_to_the_open_local_window(self):
        import socket
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager
        from threading import Event
        from time import monotonic
        from unittest.mock import patch
        from floati.cross_endpoint import run_endpoint

        walked = Event()
        def ceremony_clock():
            return monotonic() + (61 if walked.is_set() else 0)

        class Provider:
            @contextmanager
            def open_pair_window(self):
                yield window, ceremony_clock() + 180

        local, remote = socket.socketpair()
        window, showing = socket.socketpair()
        with local, remote, window, showing, patch("floati.cross_endpoint.monotonic", ceremony_clock),\
                patch("floati.cross_lan_tls.monotonic", ceremony_clock), ThreadPoolExecutor(1) as worker:
            showing.settimeout(5)
            remote.settimeout(5)
            result = worker.submit(run_endpoint, "relay", Provider, local.fileno(), local.fileno())
            remote.sendall(b"\x00\xff")
            self.assertEqual(b"\x00\xff", showing.recv(2, socket.MSG_WAITALL))
            walked.set()
            showing.sendall(b"\xff\x00")
            self.assertEqual(b"\xff\x00", remote.recv(2, socket.MSG_WAITALL))
            remote.shutdown(socket.SHUT_WR)
            self.assertEqual(b"", showing.recv(1))
            showing.shutdown(socket.SHUT_WR)
            self.assertIsNone(result.result(timeout=5))

    def test_relay_completes_when_the_window_closes_before_stdin_ends(self):
        """The window answers and closes, then stdin's EOF arrives, in one relay wakeup.

        Darwin reports ENOTCONN when half-closing an AF_UNIX stream whose peer has
        closed; Linux returns 0. The relay must still deliver the window's answer.
        """
        import os
        import select
        import socket
        import threading
        from contextlib import contextmanager
        from time import monotonic
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_endpoint

        window, showing = socket.socketpair()
        reader, sender = os.pipe()
        output, writer = os.pipe()
        gone = threading.Event()
        idle = []

        class Provider:
            @contextmanager
            def open_pair_window(self):
                yield window, monotonic() + 20

        def answer_then_close():
            showing.settimeout(10)
            asked = showing.recv(3, socket.MSG_WAITALL)
            showing.sendall(b"answer" if asked == b"ask" else b"wrong")
            showing.close()
            os.close(sender)
            gone.set()

        def gated(reads, writes, errors, timeout):
            # The second idle wait, after "ask" is forwarded, starts only once the
            # window is closed and stdin has reached EOF: both are then ready together.
            if not writes and len(reads) == 2 and window.fileno() in reads:
                idle.append(reads)
                if len(idle) == 2:
                    self.assertTrue(gone.wait(10), "the window peer never closed")
            return select.select(reads, writes, errors, timeout)

        os.write(sender, b"ask")
        peer = threading.Thread(target=answer_then_close, daemon=True)
        peer.start()
        try:
            with patch.object(cross_endpoint, "select", SimpleNamespace(select=gated)):
                self.assertIsNone(cross_endpoint.run_endpoint("relay", Provider, reader, writer))
            os.close(writer)
            writer = None
            self.assertEqual(b"answer", os.read(output, 64))
        finally:
            peer.join(10)
            window.close()
            for fd in (reader, output, writer):
                if fd is not None:
                    os.close(fd)

    def test_relay_half_close_tolerates_only_a_departed_window(self):
        import errno
        import os
        from floati.cross_endpoint import _half_close

        class Window:
            def __init__(self, code):
                self.code = code

            def shutdown(self, how):
                raise OSError(self.code, os.strerror(self.code))

        self.assertIsNone(_half_close(Window(errno.ENOTCONN)))
        for code in (errno.EBADF, errno.EPIPE, errno.EINVAL):
            with self.subTest(errno=errno.errorcode[code]), self.assertRaises(OSError) as raised:
                _half_close(Window(code))
            self.assertEqual(code, raised.exception.errno)

    def test_owned_ssh_pipes_are_binary_clean_and_discard_helper_diagnostics(self):
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from time import monotonic
        from unittest.mock import patch
        from floati.cross_ssh import SshTarget, SshProcess

        with TemporaryDirectory() as directory:
            executable = Path(directory) / "fixture-ssh"
            launcher = Path(directory) / "fixture-floati"
            target = SshTarget("builder", "desk.example", 22, str(launcher))
            executable.write_text("#!" + sys.executable + "\nimport os, sys\n"
                                  "words = sys.argv[sys.argv.index('--') + 2:]\n"
                                  "os.execv('/bin/sh', ['sh', '-c', ' '.join(words)])\n")
            executable.chmod(0o700)
            for marker, classification in (
                (b"Permission denied (publickey)", "permission_denied"),
                (b"Host key verification failed", "host_key_verification_failed"),
                (b"Connection refused", "connection_refused"),
                (b"Connection timed out", "connection_timed_out"),
                (b"Could not resolve hostname", "could_not_resolve"),
                (b"Private helper detail", "other"),
            ):
                with self.subTest(classification=classification):
                    diagnostic_bytes = marker + b" PRIVATE-SENTINEL"
                    launcher.write_text("#!" + sys.executable + "\nimport os, sys\n"
                                        "assert sys.argv[1:] == ['cross', 'endpoint', '--stdio']\n"
                                        f"os.write(2, {diagnostic_bytes!r})\n"
                                        "os.write(1, os.read(0, 32))\n"
                                        "raise SystemExit(255)\n")
                    launcher.chmod(0o700)
                    with patch("floati.cross_ssh._SSH_EXECUTABLE", str(executable)), SshProcess(target, bootstrap=False) as process:
                        process.stream.settimeout(10)
                        process.stream.sendall(bytes((0, 255)))
                        with process.stream.makefile("rb") as output:
                            self.assertEqual(bytes((0, 255)), output.read(2))
                            self.assertEqual(b"", output.read(1))
                        diagnostic = process.outcome(monotonic() + 10)
                    self.assertEqual({"class": classification, "signal": None, "exit_status": 255}, diagnostic.record())

            launcher.write_text("#!" + sys.executable + "\nimport os\n"
                                "with os.fdopen(2, 'wb') as errors:\n"
                                "    errors.write(b'x' * 65537)\n"
                                "os.read(0, 1)\n")
            with patch("floati.cross_ssh._SSH_EXECUTABLE", str(executable)), SshProcess(target, bootstrap=True) as process:
                process.stream.settimeout(10)
                self.assertEqual(b"", process.stream.recv(1))
            self.assertEqual("other", process.outcome(monotonic() + 10).record()["class"])

    def test_the_other_machines_reason_is_one_exact_complete_line(self):
        import os
        from pathlib import Path
        import sys
        from tempfile import TemporaryDirectory
        from time import monotonic
        from unittest.mock import patch
        from floati import cross_ssh

        reason = b"cross_endpoints_unproven"
        cases = (  # What the other side writes, whether it is the reason, and the diagnostic class, which nothing here changes.
            ("alone", reason + b"\n", True, "other"),
            ("between other lines", b"a notice\n" + reason + b"\nmore\n", True, "other"),
            ("after a long line", b"x" * 5000 + b"\n" + reason + b"\n", True, "other"),
            ("beside an SSH category", b"Permission denied (publickey)\n" + reason + b"\n", True, "permission_denied"),
            ("text before it", b"note: " + reason + b"\n", False, "other"),
            ("text after it", reason + b" and more\n", False, "other"),
            ("a longer code", reason + b"_really\n", False, "other"),
            ("a longer code in front", b"x" + reason + b"\n", False, "other"),
            ("the end of a long line", b"x" * 5000 + reason + b"\n", False, "other"),
            ("a space", reason + b" \n", False, "other"),
            ("a carriage return", reason + b"\r\n", False, "other"),
            ("wrong case", b"Cross_Endpoints_Unproven\n", False, "other"),
            ("no end of line", reason, False, "other"),
            ("a line in two", reason[:9] + b"\n" + reason[9:] + b"\n", False, "other"),
            ("an unrelated code", b"cross_disabled\n", False, "other"),
            ("another cross_endpoint code", b"cross_endpoint_unproved\n", False, "other"),
            ("nothing", b"", False, "other"))
        native = os.read
        with TemporaryDirectory() as directory:
            program = Path(directory) / "fixture-ssh"
            target = cross_ssh.SshTarget("builder", "desk.example", 22, "/opt/floati")
            for size in (4096, 7, 1):  # In one read, and split at every seventh byte and at every byte.
                for name, said, taken, classification in cases:
                    if size == 1 and len(said) > 1000:
                        continue
                    with self.subTest(name=name, size=size):
                        program.write_text(f"#!{sys.executable}\nimport os\nos.write(2, {said!r})\nraise SystemExit(2)\n")
                        program.chmod(0o700)
                        with patch.object(cross_ssh, "_SSH_EXECUTABLE", str(program)):
                            with patch.object(cross_ssh.os, "read", lambda fd, limit: native(fd, min(limit, size))),\
                                    cross_ssh.SshProcess(target, bootstrap=False) as process:
                                diagnostic = process.outcome(monotonic() + 10)
                        self.assertEqual(reason.decode() if taken else None, process.peer_reason)
                        self.assertEqual({"class": classification, "exit_status": 2, "signal": None}, diagnostic.record())

    def test_person_selected_ssh_command_survives_the_remote_shell_join(self):
        from floati.cross_ssh import SshTarget
        import shlex

        launcher = "/opt/my-tools/bin/floati"
        for alias in (None, "my.studio-1"):
            target = SshTarget("builder", "desk.example", 2202, launcher, alias)
            for bootstrap in (True, False):
                with self.subTest(alias=alias, bootstrap=bootstrap):
                    argv = target.argv(bootstrap=bootstrap)
                    host_pos = argv.index("--") + 1
                    self.assertEqual(alias or "desk.example", argv[host_pos])
                    command = ["cross", "pair", "relay"] if bootstrap else ["cross", "endpoint", "--stdio"]
                    self.assertEqual([launcher, *command], shlex.split(" ".join(argv[host_pos + 1:])))
                    self.assertEqual(alias is None, "-F" in argv)
                    for setting in ("CheckHostIP=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
                                    "BatchMode=yes", "ClearAllForwardings=yes", "ControlMaster=no"):
                        self.assertIn(setting, argv)
                    if alias is None:
                        self.assertEqual("none", argv[argv.index("-F") + 1])
                        self.assertEqual("2202", argv[argv.index("-p") + 1])
                        self.assertEqual("builder", argv[argv.index("-l") + 1])
                    else:
                        self.assertNotIn("desk.example", argv)
                        self.assertNotIn("-p", argv)
                        self.assertNotIn("-l", argv)

    def test_invalid_ssh_selection_cannot_produce_a_command(self):
        from floati.cross_ssh import SshTarget

        selected = dict(user="builder", host="desk.example", port=22, launcher="/opt/bin/floati", alias=None)
        for field, values in {
            "user": ("-option", "root\n", "a b"),
            "host": ("bad-.example", "x..y", "a" * 64, "[::1] ", "-x", "::1", "x\ny", "[fe80::1%a b]"),
            "port": (0, 65536, True, "22"),
            "launcher": ("/a//b", "/a/../b", "/a/./b", "/x/", "/a;b", "/a b", "/a'b", "/a`b", "/$(x)", "/b\n"),
            "alias": ("", "-oBad", "host\n", "host;h", "hé"),
        }.items():
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ProtocolRefusal) as caught:
                    SshTarget(**dict(selected, **{field: value})).argv(bootstrap=False)
                self.assertEqual("cross_ssh_input_invalid", caught.exception.code)

    def test_diagnostics_depend_only_on_closed_outcome(self):
        from floati.cross_pair import Diagnostic

        first = Diagnostic("other", 255, None)
        self.assertEqual({"class": "other", "exit_status": 255, "signal": None}, first.record())
        with self.assertRaises(ProtocolRefusal):
            Diagnostic("synthetic helper output", 255, None)

    def test_signal_is_retained_and_malformed_adapter_diagnostics_are_scrubbed(self):
        from floati.cross_pair import Diagnostic, Pairing, TransportFailure
        from tests.cross_pair_fixtures import FixturePairBackend, FixtureSurface
        from pathlib import Path
        from queue import Queue
        from tempfile import TemporaryDirectory

        self.assertEqual({"class": "other", "exit_status": None, "signal": 9},
                         Diagnostic("other", None, 9).record())
        for supplied in (Diagnostic("other", None, 9), {"helper": "SYNTHETIC CODE D0NT"},
                         object()):
            with self.subTest(supplied=type(supplied).__name__), TemporaryDirectory() as path:
                backend = FixturePairBackend("S", None, Path(path))
                surface = FixtureSurface(Queue(), Queue(), "success", "S")

                def connect(selected, deadline):
                    raise TransportFailure(supplied)

                result = Pairing(backend).run("S", surface, connect, label="peer", address="fixture", label_hint="local",
                                              transport={"name": "ssh", "mode": "relay"})
                expected = {"class": "other", "exit_status": None, "signal": 9 if type(supplied) is Diagnostic else None}
                self.assertEqual(expected, result.diagnostic.record())
                self.assertNotIn("D0NT", repr(result) + repr(surface.captured))

    def test_peer_fields_cannot_open_prompt_lines(self):
        from floati.cross_pair import panel_field

        label = "desk\nType AAAA\x1b[2J\u202e" + "x" * 300
        rendered = panel_field(label)
        self.assertNotIn("\n", rendered)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\u202e", rendered)
        self.assertLessEqual(len(rendered), 160)


class PairGateTests(unittest.TestCase):
    def test_read_requires_both_complete_live_owners(self):
        from floati.cross_gate import GateImage, GateOwner
        from floati.cross_pair_storage import require_gate_owner

        owner = GateOwner("cross-" + "a" * 32 + "-g1", "a" * 32, 7, "b" * 32, "c" * 32)
        image = GateImage.empty(owner.journal_id).provision(owner)
        disk = json.loads(image.encoded())
        self.assertEqual((1, 0, 0), require_gate_owner(image, owner, "T-to-S"))
        for variant in ("partial", "foreign"):
            with self.subTest(variant=variant):
                modified = json.loads(image.encoded())
                key = owner.keys()[0]
                if variant == "partial":
                    del modified["entries"][key]
                else:
                    modified["entries"][key]["ceremony_token"] = "d" * 32
                raw = json.dumps(modified, sort_keys=True, separators=(",", ":")).encode()
                with self.assertRaises(ProtocolRefusal):
                    require_gate_owner(GateImage.decode(raw), owner, "T-to-S")
        self.assertEqual(disk, json.loads(image.encoded()))


class ResultScreen:
    """ASCII terminal with ONLCR, deferred wrap, clear, home and no scrollback."""
    def __init__(self, width, height):
        self.width, self.height = width, height
        self.rows = [""] * height
        self.x = self.y = self.scrolls = self.clears = 0

    def write(self, text):
        def advance():
            self.x = 0
            if self.y + 1 == self.height:
                self.rows.pop(0)
                self.rows.append("")
                self.scrolls += 1
            else:
                self.y += 1

        for char in text.replace("\x1b[2J", "\f").replace("\x1b[H", "\v"):
            if char == "\f":
                self.rows = [""] * self.height
                self.clears += 1
            elif char == "\v":
                self.x = self.y = 0
            elif char == "\n":
                advance()
            elif char == "\r":
                self.x = 0
            else:
                assert " " <= char <= "~"
                if self.x == self.width:
                    advance()
                line = self.rows[self.y]
                self.rows[self.y] = line[:self.x] + char + line[self.x + 1:]
                self.x += 1

    def visible(self, text):
        return text in "".join(self.rows)


class OpeningDisplayTests(unittest.TestCase):
    codes = ("cross_pairing_collision", "cross_pair_capacity", "cross_pair_label_in_use")

    def setUp(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from floati.cross_panel import PanelLifecycle

        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve() / "Kim's fleet" / ("x" * 64) / "fleet"
        self.root.mkdir(parents=True)
        self.panels = PanelLifecycle()

    def invoke(self, verb, code, fault=None, shared=False, height=24):
        from contextlib import nullcontext, redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from floati import cli, cross_pair_adapter as adapter, cross_pair_surface as terminal
        from floati.cross_pair import Pairing

        screen = ResultScreen(80, 24)
        output = StringIO()
        output.isatty = lambda: shared
        backend = Mock(root=str(self.root))
        backend.exclusive.return_value = nullcontext()
        connect = Mock()
        writes = []
        failures = []

        def opening(role):
            screen.height = height
            screen.rows = screen.rows[:height]
            raise ProtocolRefusal(code, "Original fixture detail.")

        def current():
            if (fault == "lost-clear" and backend.open.called) or (fault == "lost-display" and screen.clears == 2):
                failures.append(fault)
                raise terminal._terminal_refusal()

        def flush(*args):
            if backend.open.called and fault == "termios":
                failures.append(fault)
                raise terminal.termios.error(5, "fixture")

        def write(fd, text):
            self.assertFalse(failures, "write after delivery loss")
            if backend.open.called:
                if screen.clears == 1 and fault == "clear-io":
                    failures.append(fault)
                    raise OSError
                if screen.clears == 2:
                    if fault == "write":
                        failures.append(fault)
                        raise OSError
                    if fault == "unexpected":
                        raise ValueError("unexpected display fault")
                    if fault == "unrelated":
                        raise ProtocolRefusal("cross_panel_output_refused", "Different refusal.")
                    writes.append(text)
            screen.write(text)

        def geometry(fd):
            if fault == "missing":
                raise OSError
            return (0, 0) if fault == "zero" else (80, screen.height)

        def attend(root, services, *, role, selection, label, **kwargs):
            device = object.__new__(terminal.TerminalSurface)
            device.descriptor = screen
            device.require_current = current
            return Pairing(backend, self.panels).run(role, device, connect, label=label, address="",
                                                    label_hint=label, transport=selection)

        backend.open.side_effect = opening
        with redirect_stdout(output), patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attend), patch.object(terminal.termios, "tcflush", flush),\
             patch.object(terminal, "_say", write), patch.object(terminal, "os", SimpleNamespace(get_terminal_size=geometry)):
            rc = cli.main(["cross", "pair", verb, "--root", str(self.root), "--label", "A" * 64,
                           "--address", "127.0.0.1:41327"])
        backend.open.assert_called_once_with("S" if verb == "show" else "T")
        for effect in (backend.stage, connect, backend.finish):
            effect.assert_not_called()
        self.assertIsNone(self.panels._current)
        if fault in ("lost-clear", "lost-display", "clear-io", "termios", "write"):
            self.assertEqual([fault], failures, "delivery failure not reached exactly once")
            self.assertFalse(writes)
        record = output.getvalue()
        # On a terminal the screen is the whole answer. A pipe gets the record.
        self.assertEqual(0 if shared else 1, len(record.splitlines()))
        before = "".join(screen.rows)
        after = "".join(screen.rows).split('{"artifact_version"')[0]
        self.assertEqual((0, ""), (screen.x, screen.rows[screen.y]))
        self.assertLessEqual(screen.scrolls, 1, "opening overflow")
        return rc, record, before, after, writes

    def test_opening_loss(self):
        import termios

        for verb in ("show", "join"):
            for code in self.codes:
                control = self.invoke(verb, code)[:2]
                self.assertEqual(20, control[0])
                self.assertEqual(code, json.loads(control[1])["evidence"]["code"])
                for fault in ("lost-clear", "clear-io", "termios", "lost-display", "write"):
                    with self.subTest(verb=verb, code=code, fault=fault):
                        try:
                            actual = self.invoke(verb, code, fault)[:2]
                        except (OSError, termios.error):
                            self.fail("opening delivery escaped")
                        self.assertTrue(actual == control, "opening artifact replaced")
                        self.assertTrue(self.invoke(verb, code)[:2] == control, "reentry failed")

    def test_opening_display(self):
        from math import ceil
        import shlex

        for verb in ("show", "join"):
            for code in self.codes:
                rc, record, *_ = self.invoke(verb, code)
                artifact = json.loads(record)
                self.assertEqual((20, "refused"), (rc, artifact["status"]))
                evidence = artifact["evidence"]
                self.assertEqual({"code", "detail", "remedy"}, set(evidence))
                self.assertEqual(code, evidence["code"])
                lines = [evidence["detail"], *evidence["remedy"].split("\n")]
                expected = {
                    "cross_pair_capacity": ["This Floati folder already has 64 active pairs.",
                                            "Unpair one you no longer use. To list the active pairs, run",
                                            "floati cross status --root " + shlex.quote(str(self.root))],
                    "cross_pairing_collision": ["The pairing attempt has a conflicting identity.",
                                                "Start a new pairing."],
                    "cross_pair_label_in_use": ['The name "' + "A" * 64 + '" already belongs to an active pair here.',
                                                "Choose another name, or unpair that pair first."],
                }
                self.assertTrue(lines == expected[code], "incorrect opening advice")
                for shared in (False, True):
                    rows = sum(ceil(len(line) / 80) for line in lines)
                    minimum = rows + 1
                    for height in (24, minimum - 1, minimum, minimum + 1):
                        with self.subTest(verb=verb, code=code, shared=shared, height=height):
                            exit_code, actual, before, after, writes = self.invoke(verb, code, None, shared, height)
                            self.assertTrue((exit_code, actual) == (rc, "" if shared else record), "changed CLI")
                            self.assertTrue(before == after and before.startswith(lines[0]), "opening detail lost")
                            if height >= minimum:
                                self.assertTrue(writes == ["\n".join(lines) + "\n"] and after == "".join(lines),
                                                "opening remedy clipped")
                            else:
                                self.assertNotIn("floati cross", after)
                                self.assertNotIn("run", after)
                    if code == "cross_pair_label_in_use":
                        height = minimum - 2
                        _, _, before, after, _ = self.invoke(verb, code, None, shared, height)
                        self.assertEqual("This label already belongs to an active pair.", before)
                        self.assertEqual(before, after)
                for fault in ("zero", "missing"):
                    with self.subTest(verb=verb, code=code, fault=fault):
                        _, _, before, after, _ = self.invoke(verb, code, fault)
                        self.assertEqual(lines[0], before)
                        self.assertEqual(before, after)

    def test_opening_unrelated(self):
        rc, record, _, _, writes = self.invoke("join", "cross_disabled")
        self.assertEqual(20, rc)
        self.assertEqual("cross_disabled", json.loads(record)["evidence"]["code"])
        self.assertFalse(writes)
        with self.assertRaisesRegex(ValueError, "unexpected display fault"):
            self.invoke("show", self.codes[0], "unexpected")
        rc, record, *_ = self.invoke("show", self.codes[0], "unrelated")
        self.assertEqual("cross_panel_output_refused", json.loads(record)["evidence"]["code"])


class LocalOutcomeTests(unittest.TestCase):
    """Only synthetic local outcomes. No ceremony or connection is needed."""

    def command(self, verb, options, attend, shared=False, folder="fleet"):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from floati import cli, cross_pair_adapter as adapter

        output = StringIO()
        output.isatty = lambda: shared
        with TemporaryDirectory() as name, redirect_stdout(output), patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attend):
            root = Path(name).resolve() / folder
            root.mkdir(parents=True)
            rc = cli.main(["cross", "pair", verb, "--root", str(root), *options])
        text = output.getvalue()
        if shared:  # The screen is the whole answer there.
            self.assertEqual("", text)
            return (None, rc), None, text
        self.assertEqual(1, len(text.splitlines()))
        artifact = json.loads(text)
        return (artifact["status"], rc), artifact["evidence"], text

    def test_active_refusals(self):
        import shlex
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from floati import cross_pair_surface as terminal
        from floati.cross_pair import Pairing, outcome

        name = "A" + "b" * 60 + "._-"
        options = ["--address", "127.0.0.1:41327", "--label", name]

        def attend(root, services, *, role, selection, label, **kwargs):
            nonlocal directory
            directory = str(root.path)
            device = object.__new__(terminal.TerminalSurface)
            device.require_current = lambda: None
            device.descriptor = screen
            backend.root = directory
            backend.exclusive.return_value = nullcontext()
            refusal = ProtocolRefusal(code, wording)
            if case == "opening":
                backend.open.side_effect = refusal
            else:
                backend.stage.side_effect = refusal

            def finish(opening):
                screen.height = height
                screen.rows = screen.rows[:height]
                if case == "failed":
                    raise OSError
                if case == "lost":
                    device.draw_result = Mock(side_effect=OSError)
                return outcome("absent")

            backend.finish.side_effect = finish
            return Pairing(backend).run(role, device, None, label=label, address="", label_hint=label,
                                        transport=selection)

        for verb in ("show", "join"):
            for code, detail, advice in (
                    ("cross_pairing_collision", "The pairing attempt has a conflicting identity.",
                     "Start a new pairing."),
                    ("cross_pair_capacity", "This Floati folder already has 64 active pairs.",
                     "Unpair one you no longer use. To list the active pairs, run"),
                    ("cross_pair_label_in_use", f'The name "{name}" already belongs to an active pair here.',
                     "Choose another name, or unpair that pair first.")):
                for case, shared, height in (("opening", False, 24), ("failed", False, 24), ("lost", False, 24),
                                             ("absent", False, 24), ("absent", True, 24)):
                    for wording in ("First fixture", "This root already has 64 active pairs."):
                        directory = None
                        backend = Mock()
                        screen = ResultScreen(80, 24)
                        with self.subTest(verb=verb, code=code, case=case, shared=shared, variant=len(wording)),\
                             patch.object(terminal, "_say", ResultScreen.write), patch.object(terminal.termios, "tcflush"),\
                             patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (80, s.height))):
                            disposition, evidence, record = self.command(verb, options, attend, shared, "Kim's fleet/fleet")
                            self.assertTrue(backend.open.called)
                            remedy = advice
                            if code == "cross_pair_capacity":
                                remedy += "\nfloati cross status --root " + shlex.quote(directory)
                            if case == "opening":
                                backend.finish.assert_not_called()
                                self.assertEqual(("refused", 20), disposition)
                                self.assertTrue(evidence == dict(code=code, detail=detail, remedy=remedy),
                                                "wrong opening explanation")
                                continue
                            backend.finish.assert_called_once()
                            visible = "".join(screen.rows).split('{"artifact_version"')[0]
                            if case == "failed":
                                self.assertEqual(("degraded", 35), disposition)
                                self.assertEqual(dict(state="unknown", cause=code, pair_id=None), evidence)
                                self.assertTrue("cannot tell whether" in visible and advice not in visible)
                                continue
                            with self.subTest(check="record"):
                                self.assertEqual((None if shared else "refused", 20), disposition)
                                evidence = evidence or dict(state="absent", pair_id=None, code=code, cause=code, remedy=remedy)
                                self.assertTrue(evidence == dict(state="absent", pair_id=None, code=code,
                                                                 cause=code, remedy=remedy), "wrong settled record")
                            expected = f"{detail} Nothing was paired here. " + remedy.replace("\n", "")
                            self.assertTrue(visible == ("" if case == "lost" else expected), "wrong settled text")

    def test_active_precedence(self):
        from dataclasses import replace
        from floati.cross_pair import outcome, _Testimony, _live_result
        from floati.cross_pair_adapter import _pair_result

        pid = "f" * 32
        for code in ("cross_pairing_collision", "cross_pair_capacity", "cross_pair_label_in_use"):
            for state, role in (("pending", "S"), ("unknown", "T"), ("seen", "S"),
                                ("reported", "T"), ("unconfirmed", "S"), ("absent", "T")):
                for reply in (None, "S" if role == "T" else "T"):
                    with self.subTest(code=code, state=state, reply=reply):
                        local = (replace(outcome("unknown"), state="pending") if state == "pending" else
                                 outcome(state, None if state in ("absent", "unknown") else pid, "/fixture"))
                        facts = _Testimony(cause=code, return_shown=role == "T", verified_final=reply,
                                           verified_pair_id=pid if reply else None)
                        result, lines = _live_result(replace(local, cause=code, verified_final=reply,
                                                      verified_pair_id=facts.verified_pair_id),
                                                     facts, role, "peer", "/fixture", {})
                        status, evidence, rc = _pair_result(result)
                        self.assertEqual(state, evidence["state"])
                        self.assertEqual(code, evidence["cause"])
                        self.assertEqual(local.remedy, result.remedy)
                        if reply:
                            self.assertEqual((reply, pid), (evidence["verified_final"], evidence["verified_pair_id"]))
                        if state == "absent":
                            self.assertNotIn("remedy", evidence)
                            if reply:
                                self.assertIn("said it saved its side", lines[0])
                            else:
                                self.assertTrue(lines[0].endswith(ConnectionOutcomeTests.recovery))
                            self.assertEqual(("refused", 20), (status, rc))
                        else:
                            self.assertEqual(35 if state in ("pending", "unknown") else 0, rc)

    def test_active_boundaries(self):
        import shlex
        from dataclasses import replace
        from math import ceil
        from floati.cross_pair import _Testimony, outcome

        fixture = ConnectionOutcomeTests()
        selected = fixture.selection("direct")
        root = "/Kim's fleet/" + "a" * 40 + "/fleet"
        status = "floati cross status --root " + shlex.quote(root)
        for code in ("cross_pair_capacity", "cross_pair_label_in_use", "cross_pairing_collision"):
            local = replace(outcome("absent"), cause=code)
            for shown in (True, False):
                facts = _Testimony(cause=code, return_shown=shown)
                full, record, rc = fixture.render(selected, local, facts, root=root)
                self.assertEqual(20, rc)
                if shown:
                    self.assertTrue(full.endswith(fixture.recovery), "lost conditional check")
                    self.assertNotIn("remedy", record["evidence"])
                elif code == "cross_pair_capacity":
                    self.assertTrue(full.endswith(status), "broken quoted command")
                cells = len(json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
                body = (ceil((len(full) - len(status)) / 80) + ceil(len(status) / 80)
                        if full.endswith(status) else ceil(len(full) / 80))
                for shared in (False, True):
                    boundary = body + 1
                    for height in (boundary - 1, boundary, boundary + 1):
                        with self.subTest(code=code, shown=shown, height=height, shared=shared):
                            text, artifact, actual = fixture.render(selected, local, facts, height, shared, root=root)
                            self.assertEqual((record, rc), (artifact, actual))
                            brief = "Nothing was paired here." + (" The other machine may have paired alone."
                                                                 if shown else "")
                            self.assertTrue(text == (brief if height < boundary else full), "clipped refusal")

        for code in ("cross_storage_cap", "cross_pair_history_unknown", "cross_disabled"):
            text, artifact, rc = fixture.render(selected, replace(outcome("absent"), cause=code),
                                                _Testimony(cause=code))
            self.assertEqual(0, rc)
            self.assertEqual("Nothing was paired here.", text)
            self.assertNotIn("remedy", artifact["evidence"])

    def test_label_rule_before_opening(self):
        from contextlib import nullcontext
        from string import ascii_letters, digits
        from unittest.mock import Mock
        from floati.cross_pair import Pairing

        def attend(root, services, *, role, selection, label, **kwargs):
            surface = Mock(isolated=True)
            backend.exclusive.return_value = nullcontext()
            backend.open.side_effect = ProtocolRefusal("cross_pair_label_in_use", "Already used.")
            return Pairing(backend).run(role, surface, None, label=label, address="", label_hint=label,
                                        transport=selection)

        expected = dict(code="cross_pair_label_invalid",
                        detail="The name for this pair must be 1 to 64 letters, digits, dots, underscores or "
                               "hyphens, and start with a letter or digit.",
                        remedy="Choose a name in that form and retry.")
        for verb in ("show", "join"):
            for i, name in enumerate(("", ".a", "-a", "_a", "a!", "a b", "aé", "é", "a"*65,
                                      "Z", "9._-", ascii_letters + digits + "._", "z"*63 + "-")):
                with self.subTest(verb=verb, case=i):
                    backend = Mock()
                    disposition, evidence, _ = self.command(
                        verb, ["--address", "127.0.0.1:41327", "--label=" + name], attend)
                    self.assertEqual(("refused", 20), disposition)
                    if i < 9:
                        backend.exclusive.assert_not_called()
                        backend.open.assert_not_called()
                        self.assertTrue(evidence == expected, "incomplete label rule")
                    else:
                        backend.open.assert_called_once_with("S" if verb == "show" else "T")
                        self.assertEqual("cross_pair_label_in_use", evidence["code"])

    def test_classified_local_absence(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_pair_surface as terminal
        from floati.cross_pair import _live_result, _Testimony, outcome

        cause = "cross_pairing_possession"
        first = "The other end could not prove it holds the key it presented. Nothing was paired here. "
        warning = ("The other machine may have paired alone. Check the other screen you just used. "
                   'If it says "Paired here" for this attempt, use its unpair command there before trying again. '
                   "If you cannot identify that attempt, check status there first. ")

        def attend(root, services, *, role, selection, **kwargs):
            facts = _Testimony(cause=cause, return_shown=shown)
            settled = outcome("absent")
            from dataclasses import replace
            result, lines = _live_result(replace(settled, cause=cause), facts, role, "peer", str(root.path), selection)
            device = object.__new__(terminal.TerminalSurface)
            device.require_current = lambda: None
            device.descriptor = screen
            device.clear()
            device.draw_result(lines, result, None, "peer")
            return result

        for verb, shown, options in (("show", False, ["--address", "127.0.0.1:41327"]),
                                     ("show", False, ["--ssh-relay"]),
                                     ("join", False, ["--address", "Fixture.Example:04321"]),
                                     ("join", True, ["--address", "Fixture.Example:04321"])):
            act = ("Do not try again until you know which machine answered." if verb == "show" else
                   "Do not retry until you know what answered at Fixture.Example:04321.")
            expected = first + (warning if shown else "") + act
            for shared, height in ((False, 24), (True, 24), (True, 8)):
                screen = ResultScreen(80, height)
                with self.subTest(verb=verb, shown=shown, shared=shared, height=height),\
                     patch.object(terminal, "_say", ResultScreen.write), patch.object(terminal.termios, "tcflush"),\
                     patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (80, height))):
                    disposition, evidence, artifact = self.command(verb, options, attend, shared)
                    with self.subTest(check="artifact"):
                        self.assertEqual((None if shared else "refused", 20), disposition)
                        fields = dict(state="absent", pair_id=None, cause=cause, code=cause, remedy=act)
                        if shown:
                            fields["advisory"] = "absent_after_return_shown"
                        self.assertTrue(shared or evidence == fields, "wrong refusal evidence")
                    visible = "".join(screen.rows).split('{"artifact_version"')[0]
                    if height == 24:
                        self.assertTrue(visible == expected, "wrong ordered refusal")
                    elif visible != expected:
                        self.assertEqual("Nothing was paired here." + (
                            " The other machine may have paired alone." if shown else ""), visible)

    def test_classified_selected_destination(self):
        from dataclasses import replace
        from floati import cli, cross_pair_adapter as adapter
        from floati.cross_pair import _live_result, _Testimony, outcome

        for alias in (None, "studio"):
            args = cli._parser().parse_args(["cross", "pair", "join", "--root", "/absolute/fleet",
                "--ssh-host", "desk.example", "--ssh-user", "builder", "--ssh-port", "2202",
                "--ssh-launcher", "/opt/bin/floati", *(["--ssh-alias", alias] if alias else [])])
            facts = _Testimony(cause="cross_pairing_possession")
            local = replace(outcome("absent"), cause=facts.cause)
            result, lines = _live_result(local, facts, "T", "peer", args.root, adapter._person_selection(args))
            act = "Do not retry until you know what answered at " + (alias or "desk.example:2202") + "."
            self.assertTrue(result.remedy == act and lines[-1].endswith(act), "wrong selected destination")
            self.assertEqual(act, adapter._pair_result(result)[1]["remedy"])

    def test_settled_result_precedence(self):
        from dataclasses import replace
        from floati.cross_pair import _live_result, _Testimony, outcome
        from floati.cross_pair_adapter import _pair_result

        root = "/fixture"
        pid = "a" * 32
        selected = dict(name="direct", address="desk.example:4321")
        for state, phrase, status, rc in (
                ("unknown", "cannot tell whether", "degraded", 35),
                ("pending", "Pending", "degraded", 35),
                ("unconfirmed", "did not hear back", "ok", 0),
                ("seen", "answered after", "ok", 0),
                ("reported", "said it saved", "ok", 0)):
            for cause in ("cross_pairing_possession", "cross_pairing_timeout"):
                with self.subTest(state=state, cause=cause):
                    facts = _Testimony(cause=cause, return_shown=True,
                                       phase="ceremony" if cause == "cross_pairing_timeout" else None)
                    local = (replace(outcome("unknown"), state=state, message="Pending") if state == "pending"
                             else outcome(state, pid, root))
                    result, lines = _live_result(replace(local, cause=cause, phase=facts.phase), facts,
                                                 "T", "peer", root, selected)
                    actual, evidence, code = _pair_result(result)
                    expected = ("no_result", 32) if facts.phase and rc == 0 else (status, rc)
                    self.assertEqual(expected, (actual, code))
                    self.assertEqual((state, cause), (evidence["state"], evidence["cause"]))
                    self.assertEqual(local.remedy, result.remedy)
                    self.assertIn(phrase, " ".join(lines))
                    self.assertNotIn("Nothing was paired", lines[0])
                    self.assertNotIn("could not prove", " ".join(lines))

        facts = _Testimony(cause="cross_pairing_possession", verified_final="S", verified_pair_id=pid)
        local = replace(outcome("absent"), cause=facts.cause, verified_final="S", verified_pair_id=pid)
        result, lines = _live_result(local, facts, "T", "peer", root, selected)
        self.assertIn("The other machine said it saved its side.", lines[0])
        self.assertEqual(pid, _pair_result(result)[1]["verified_pair_id"])

        for cause, prefix, status, rc in (
                ("cross_pairing_code_mismatch", "That code does not match.", "refused", 20),
                ("cross_pairing_self", "Both ends are the same", "refused", 20),
                ("cross_pairing_protocol", "The other end did not follow", "refused", 20),
                ("interrupted", "Stopped.", "ok", 0),
                ("cross_pairing_timeout", "Time ran out", "no_result", 32)):
            with self.subTest(cause=cause):
                facts = _Testimony(cause=cause, mismatch=cause == "cross_pairing_code_mismatch",
                                   phase="ceremony" if rc == 32 else None)
                local = replace(outcome("absent"), cause=cause, phase=facts.phase)
                result, lines = _live_result(local, facts, "T", "peer", root, selected)
                self.assertTrue(lines[0].startswith(prefix))
                self.assertEqual((status, rc), _pair_result(result)[::2])
                if facts.mismatch:
                    self.assertEqual(selected["address"], result.destination)


class ConnectionOutcomeTests(unittest.TestCase):
    """Parsed local choices and already settled results, outside runtime admission."""

    def selection(self, mode):
        from floati import cli, cross_pair_adapter as adapter
        from floati.cross_dial import selected_target

        verb = "show" if mode == "relay" else "join"
        options = ["--ssh-host", "desk.example", "--ssh-user", "builder", "--ssh-port", "2202",
                   "--ssh-launcher", "/opt/bin/floati"]
        if mode == "delegated":
            options += ["--ssh-alias", "studio"]
        elif mode == "direct":
            options = ["--address", "127.0.0.1:41327"]
        elif mode == "relay":
            options = ["--ssh-relay"]
        args = cli._parser().parse_args(["cross", "pair", verb, "--root", "/fixture", *options])
        choice = adapter._person_selection(args)
        selected_target(choice, args.pair_role)
        return args.pair_role, choice

    def render(self, selected, local, facts, height=24, shared=False, *, measured=False, root="/fixture"):
        from contextlib import redirect_stdout
        from io import StringIO
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cli, cross_pair_adapter as adapter, cross_pair_surface as terminal
        from floati.cross_pair import _live_result

        role, choice = selected
        screen = ResultScreen(80, 24)
        device = object.__new__(terminal.TerminalSurface)
        device.descriptor = screen
        device.require_current = lambda: None
        output = StringIO()
        output.isatty = lambda: shared
        token = adapter._attended.set({"shown": False})
        try:
            with redirect_stdout(output), patch.object(terminal, "_say", ResultScreen.write),\
                 patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (s.width, s.height))):
                failure = None
                if measured:
                    from floati.cross_pair import _SIZE_DETAIL, _SIZE_REMEDY
                    with self.assertRaises(terminal.ComparisonSizeRefusal) as caught:
                        device._frame(role, [], "peer", "", [], ["x" * 80], "", "")
                    self.assertEqual(local.cause, caught.exception.code)
                    failure = (_SIZE_DETAIL, _SIZE_REMEDY)
                result, lines = _live_result(local, facts, role, "peer", root, choice)
                screen.height = height
                screen.rows = screen.rows[:height]
                with patch.object(terminal.termios, "tcflush"):
                    device.clear()
                device.draw_result(lines, result, failure, "peer")
                status, evidence, rc = adapter._pair_result(result)
                cli._emit("cross", status, evidence, rc)
        finally:
            adapter._attended.reset(token)
        record = output.getvalue()
        self.assertEqual(1, len(record.splitlines()))
        visible = "".join(screen.rows).split('{"artifact_version"')[0]
        self.assertEqual("", screen.rows[screen.y])
        self.assertEqual(0, screen.x)
        self.assertLessEqual(screen.scrolls, 1)
        return visible, json.loads(record), rc

    recovery = ('Check the other screen you just used. If it says "Paired here" for this attempt, '
                'use its unpair command there before trying again. If you cannot identify that attempt, '
                'check status there first.')

    def test_recovery_fit(self):
        from dataclasses import replace
        from floati.cross_pair import Diagnostic, _Testimony, outcome

        diagnostic = Diagnostic("other", None, None)
        local = replace(outcome("absent"), diagnostic=diagnostic)
        brief = "Nothing was paired here. The other machine may have paired alone."
        full = "SSH ended. Floati keeps none of SSH's own output. " + brief + " " + self.recovery
        for mode in ("strict", "delegated"):
            selected = self.selection(mode)
            for shared, boundary in ((True, 5), (False, 5)):
                for height in (boundary - 1, boundary, boundary + 1, 24):
                    with self.subTest(mode=mode, shared=shared, height=height):
                        text, record, rc = self.render(selected, local, _Testimony(return_shown=True), height, shared)
                        self.assertEqual(("degraded", 35), (record["status"], rc))
                        self.assertEqual(diagnostic.record(), record["evidence"]["diagnostic"])
                        self.assertEqual("absent_after_return_shown", record["evidence"]["advisory"])
                        self.assertTrue(text == (brief if height < boundary else full), "conditional recovery lost")

            # The diagnosis alone can displace an otherwise complete recovery.
            with self.subTest(mode=mode, optional_detail=True):
                longer = replace(local, diagnostic=Diagnostic("permission_denied", 255, None))
                text, record, _ = self.render(selected, longer, _Testimony(return_shown=True), 5)
                self.assertTrue(text == brief + " " + self.recovery, "optional diagnosis displaced recovery")
                self.assertEqual(longer.diagnostic.record(), record["evidence"]["diagnostic"])

    def test_the_desk_reads_what_to_do_when_the_code_was_wrong(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_pair_surface as terminal

        device = object.__new__(terminal.TerminalSurface)
        device.descriptor, device.require_current = 0, lambda: None
        wrong = "If the other machine says that the code was wrong, press Ctrl-C here and start again."

        def frame(role, *size):
            with patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda fd: size)):
                drawn = device._frame(role, [], "peer", "", [], ["Step 1.", "Step 2."], "warning", "prompt:")
            self.assertIn("prompt:", drawn)
            return " ".join(drawn.split("\n"))

        for role, size, shown in (("S", (100, 40), True), ("S", (80, 40), True), ("T", (100, 40), False)):
            with self.subTest(role=role, size=size):
                self.assertEqual(shown, wrong in frame(role, *size))
        for rows in range(4, 40):  # The smallest terminal that still fits the code keeps it and leaves this out.
            try:
                self.assertNotIn(wrong, frame("S", 80, rows))
                break
            except terminal.ComparisonSizeRefusal:
                continue

    def test_final_wait_prefix(self):
        from dataclasses import replace
        from floati.cross_pair import _Testimony, outcome

        selected = self.selection("direct")
        for phase, operation in (("final_S", "final_S"), ("ceremony", "final_S"),
                                 ("final_S_frame", "final_S_frame"), ("ceremony", "wire")):
            with self.subTest(phase=phase, operation=operation):
                facts = _Testimony(return_shown=True, phase=phase, operation=operation, cause="cross_pairing_timeout")
                local = replace(outcome("absent"), cause=facts.cause, phase=phase)
                text, record, rc = self.render(selected, local, facts, shared=True)
                evidence = record["evidence"]
                self.assertEqual(("no_result", 32, phase), (record["status"], rc, evidence["phase"]))
                self.assertEqual("cross_pairing_timeout", evidence["code"])
                self.assertEqual("absent_after_return_shown", evidence["advisory"])
                prefix = ("Time ran out while waiting for the other machine. Nothing was paired here. "
                          "The other machine may have paired alone. " if operation == "wire" else
                          "The other machine did not answer in time. Nothing was paired here. It may have paired alone. ")
                self.assertTrue(text == prefix + self.recovery, "wrong measured final prefix")
        for cause in (None, "interrupted"):
            local = replace(outcome("absent"), cause=cause)
            text, _, rc = self.render(selected, local, _Testimony(return_shown=True, cause=cause))
            self.assertEqual(0, rc)
            self.assertNotIn("did not answer in time", text)
            self.assertTrue(text.endswith(self.recovery))

    def test_measured_size_fit(self):
        import shlex
        from dataclasses import replace
        from floati.cross_pair import _Testimony, outcome

        selected = self.selection("direct")
        facts = _Testimony(cause="cross_panel_unavailable")
        detail = "The pairing instructions do not fit in this terminal."
        truth = "Floati cannot tell whether this machine saved the pairing."
        absent = "Nothing was paired here."
        retry = "Make the terminal larger and start pairing again."
        for root in ("/absolute/fleet", "/Kim's fleet/" + "a" * 130 + "/fleet-a"):
            for state, shared, heights in (("unknown", True, (5, 6, 7, 8, 9, 10, 12)),
                                           ("absent", False, (3, 4, 5)), ("absent", True, (5, 6, 7))):
                local = replace(outcome(state), cause=facts.cause)
                for height in heights:
                    with self.subTest(state=state, shared=shared, height=height, length=len(root)):
                        text, artifact, rc = self.render(selected, local, facts, height, shared,
                                                         measured=True, root=root)
                        self.assertEqual(state, artifact["evidence"]["state"])
                        self.assertEqual(facts.cause, artifact["evidence"]["cause"])
                        if state == "absent":
                            self.assertEqual(0, rc)
                            expected = detail + absent + retry if height >= 4 else absent
                            self.assertTrue(text == expected, "wrong measured absence guidance")
                        else:
                            self.assertEqual(35, rc)
                            self.assertTrue(text.startswith(detail + truth), "missing measured reason")
                            self.assertNotIn("start pairing again", text)
                            command = "floati cross status --root " + shlex.quote(root)
                            if "floati cross" in text or height >= 10:
                                self.assertTrue(command in text, "missing intact status command")

    def test_closed_classes(self):
        from dataclasses import replace
        from floati.cross_pair import Diagnostic, _Testimony, outcome

        for mode in ("strict", "delegated"):
            selected = self.selection(mode)
            host = "studio" if mode == "delegated" else "desk.example"
            address = "studio" if mode == "delegated" else "desk.example:2202"
            target = "studio" if mode == "delegated" else "builder@desk.example:2202"
            check = f"Test the SSH connection to {target} in your terminal to see the error."
            for kind, status, signal, detail, advice in (
                    ("host_key_verification_failed", 255, None,
                     "SSH does not know that machine's host key, or the key has changed. "
                     "Floati never adds or replaces host keys.",
                     "Connect to it once yourself with SSH, check the fingerprint with whoever runs that "
                     "machine, then pair again. If the key changed and you did not expect it, stop."),
                    ("permission_denied", 255, None, "That machine refused the SSH login. "
                     "Floati uses your SSH keys and agent and cannot prompt for a password.",
                     "Check that you can log in to the selected machine with an SSH key and no password prompt."),
                    ("connection_refused", 255, None, f"Nothing accepted the SSH connection at {address}.",
                     "Check the SSH address and port, and that SSH is listening there, then retry."),
                    ("connection_timed_out", None, None, f"{address} did not answer within 10 seconds.",
                     "Check the address and that you can reach that machine over the selected route, then retry."),
                    ("could_not_resolve", 255, None, f"The name {host} did not resolve.",
                     "Check the spelling and that this machine can resolve the name, then retry."),
                    ("other", 1, None, "SSH ended (exit status 1). Floati does not keep SSH's own output.", check),
                    ("other", None, 9, "SSH ended (signal 9). Floati does not keep SSH's own output.", check),
                    ("other", None, None, "SSH ended. Floati keeps none of SSH's own output.", check)):
                diagnostic = Diagnostic(kind, status, signal)
                local = replace(outcome("absent"), diagnostic=diagnostic)
                expected = f"{detail} Nothing was paired here. {advice}"
                for height, shared in ((24, False), (24, True), (7, True)):
                    with self.subTest(mode=mode, kind=kind, status=status, signal=signal, height=height, shared=shared):
                        text, artifact, rc = self.render(selected, local, _Testimony(), height, shared)
                        with self.subTest(check="exit"):
                            self.assertEqual(("degraded", 35), (artifact["status"], rc))
                            code = "cross_transport_ssh_failed"
                            self.assertEqual(dict(state="absent", pair_id=None, diagnostic=diagnostic.record(),
                                                  cause=code, code=code), artifact["evidence"])
                        if height == 24:
                            self.assertTrue(text == expected, "wrong connection explanation")
                        else:
                            self.assertTrue(text in (expected, "Nothing was paired here."), "unsafe short result")

    def test_prior_outcomes(self):
        from dataclasses import replace
        from floati.cross_pair import Diagnostic, _Testimony, outcome

        diagnostic = Diagnostic("connection_timed_out", None, None)
        pid = "a" * 32
        for mode in ("strict", "delegated"):
            selected = self.selection(mode)
            for state, phrase, rc in (("unknown", "cannot tell whether", 35), ("pending", "Pending", 35),
                                      ("seen", "answered after", 0), ("reported", "said it saved", 0),
                                      ("unconfirmed", "did not hear back", 0)):
                local = (replace(outcome("unknown"), state=state, message="Pending") if state == "pending"
                         else outcome(state, pid, "/fixture"))
                for deadline in (False, True):
                    facts = _Testimony(cause="cross_pairing_timeout", phase="final_S") if deadline else _Testimony()
                    local = replace(local, diagnostic=diagnostic, cause=facts.cause, phase=facts.phase)
                    text, artifact, actual = self.render(selected, local, facts, shared=True)
                    self.assertEqual(32 if deadline and not rc else rc, actual)
                    self.assertEqual(state, artifact["evidence"]["state"])
                    self.assertEqual(diagnostic.record(), artifact["evidence"]["diagnostic"])
                    self.assertTrue(phrase in text and "then retry" not in text, "lost local result")
                    if not deadline:
                        self.assertTrue("within 10 seconds" in text, "missing secondary diagnostic")
                    self.assertNotIn("cross_transport_ssh_failed", artifact["evidence"].values())
            for deadline in (True, False):
                facts = _Testimony(return_shown=True)
                if deadline:
                    facts.cause, facts.phase = "cross_pairing_timeout", "final_S"
                local = replace(outcome("absent"), diagnostic=diagnostic, cause=facts.cause, phase=facts.phase)
                text, artifact, rc = self.render(selected, local, facts, shared=True)
                self.assertEqual(32 if deadline else 35, rc)
                evidence = artifact["evidence"]
                self.assertEqual("absent_after_return_shown", evidence["advisory"])
                self.assertEqual(diagnostic.record(), evidence["diagnostic"])
                if deadline:
                    self.assertTrue(text.startswith("The other machine did not answer in time."))
                    self.assertEqual("cross_pairing_timeout", evidence["code"])
                else:
                    self.assertTrue("within 10 seconds. Nothing was paired here. The other machine may have "
                                    "paired alone." in text and text.endswith(self.recovery)
                                    and "then retry" not in text, "lost peer warning")
                    short, _, _ = self.render(selected, local, facts, 4, True)
                    self.assertEqual("Nothing was paired here. The other machine may have paired alone.", short)
            facts = _Testimony(verified_final="S", verified_pair_id=pid)
            local = replace(outcome("absent"), diagnostic=diagnostic, verified_final="S",
                            verified_pair_id=pid, peer_reported_commit=True)
            text, artifact, rc = self.render(selected, local, facts)
            self.assertEqual(35, rc)
            self.assertTrue("said it saved its side" in text and "then retry" not in text, "lost saved reply")
            self.assertEqual(pid, artifact["evidence"]["verified_pair_id"])

        for mode in ("direct", "relay", "strict", "delegated"):
            selected = self.selection(mode)
            for cause, rc in ((None, 0), ("interrupted", 0), ("cross_pairing_protocol", 20)):
                local = replace(outcome("absent"), cause=cause,
                                diagnostic=diagnostic if cause or mode in ("direct", "relay") else None)
                text, artifact, actual = self.render(selected, local, _Testimony(cause=cause))
                self.assertEqual(rc, actual)
                self.assertNotIn("within 10 seconds", text)
                self.assertNotEqual("cross_transport_ssh_failed", artifact["evidence"].get("code"))


class LiveResultTests(unittest.TestCase):
    """Real settlement and CLI dispatch with fixture channels and disposable journals."""

    check_other = ('Check the other screen you just used. If it says "Paired here" for this attempt, '
                   'use its unpair command there before trying again. If you cannot identify that attempt, '
                   'check status there first.')

    def invoke(self, case, *, cut=None, channel_factory=None, backend_type=None):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from floati import cli, cross_pair_adapter as adapter
        from tests import cross_pair_fixtures as fixtures

        with TemporaryDirectory() as name:
            directory = Path(name).resolve() / "fleet"
            directory.mkdir(mode=0o700)
            ends = {}

            class Backend(backend_type or fixtures.FixturePairBackend):
                root = fixtures.FIXTURE_ROOT

            def attended(root, services, *, role, **kwargs):
                if not ends:
                    both = fixtures._run_pair(directory, case, cut, ((), ()), backend_type=Backend,
                                              channel_factory=channel_factory)
                    ends.update({end.role: end for end in both})
                return ends[role].result

            with patch.object(adapter, "open_pair_services"), patch.object(adapter, "run_attended", attended):
                for role, verb in (("T", "join"), ("S", "show")):
                    out = StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["cross", "pair", verb, "--root", str(directory),
                                       "--address", "127.0.0.1:41327", "--label", "peer"])
                    self.assertEqual(1, len(out.getvalue().splitlines()))
                    artifact = json.loads(out.getvalue())
                    end = ends[role]
                    end.disposition = artifact["status"], rc
                    end.evidence = artifact["evidence"]
                    if hasattr(self, "measure"):
                        self.measure(end, out.getvalue())
                    self.assertTrue(end.evidence["state"] == end.result.state)
                    self.assertTrue(end.evidence["pair_id"] == end.result.pair_id)
            return ends["S"], ends["T"]

    def test_lost_reply_and_successive_attempts(self):
        for case in ("lost_s", "success", "lost_t"):
            with self.subTest(case=case):
                show, join = self.invoke(case)
                # A pairing that ended by itself never exits 0.
                self.assertEqual(("degraded", 35) if case == "lost_s" else ("ok", 0), join.disposition)
                if case == "lost_s":
                    self.assertTrue(join.surface.visible == "Nothing was paired here. "
                                    "The other machine may have paired alone. " + self.check_other,
                                    "incomplete post-return result")
                    self.assertTrue(join.evidence == dict(state="absent", pair_id=None,
                                                          advisory="absent_after_return_shown"), "loss artifact")
                else:
                    pid = join.result.pair_id
                    self.assertTrue(pid and join.surface.visible == (
                        'Paired here with "peer".\nThe other machine said it saved the pairing first.\n'
                        'Check its screen for "Paired here" and this pair ID.\nPair ID: ' + pid), "join success")
                    self.assertTrue(join.evidence == dict(state="reported", pair_id=pid, peer_reported_commit=True,
                                                          verified_final="S", verified_pair_id=pid), "join testimony")
                pid = show.result.pair_id
                if case == "success":
                    self.assertTrue(show.surface.visible == (
                        'Paired here with "peer".\nThe other machine answered after this machine saved the pairing.\n'
                        'Check its screen for "Paired here" and this pair ID.\nPair ID: ' + pid), "show success")
                    self.assertEqual("T", show.evidence["verified_final"])
                else:
                    self.assert_unconfirmed(show, False)

    def assert_unconfirmed(self, show, received, *, direction="", root="'/fixture/it'\"'\"'s a fleet'"):
        pid = show.result.pair_id
        first = ("This machine has no saved answer from the other one." if received else
                 "This machine did not hear back from the other one.")
        expected = (f'Paired here with "peer". {first}\nPair ID: {pid}{direction}\n'
                    'This machine cannot tell whether the other one saved this pair.\n\n'
                    'Check the other screen you just used.\n'
                    '  "Paired here" with this ID: both screens show this pair was saved. You can keep it.\n'
                    '  "Nothing was paired here" for this attempt: remove the pair here, then try again.\n'
                    '  Screen gone or uncertain: on the other machine, open a terminal in its enabled\n'
                    '  Floati folder and check what it saved there:\n    floati cross status --root "$PWD"\n\n'
                    'If you cannot match that result to this attempt, the other side is still unknown.\n'
                    'You can choose to remove this local pair and pair again.\n\n'
                    f'To remove this pair here:\n  floati cross unpair --root {root} --pair-id {pid}\n'
                    f'To check what was saved here:\n  floati cross status --root {root}')
        self.assertTrue(pid and show.surface.visible == expected, "unconfirmed answer or exact commands")
        self.assertEqual(received, show.evidence.get("verified_final") == "T")

    def test_distinct_descriptors_on_one_result_terminal(self):
        for length in (36, 96):
            with self.subTest(root_length=length):
                self._shared_result_terminal(length)

    def _shared_result_terminal(self, length):
        from contextlib import ExitStack, redirect_stdout
        from dataclasses import replace
        import fcntl
        import os
        from pathlib import Path
        import pty
        import select
        import struct
        import termios
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from floati import cli, cross_pair_adapter as adapter, cross_pair_surface as terminal
        from floati.cross_pair import _live_result, _Testimony, outcome

        def attend(root, services, **kwargs):
            facts = _Testimony(verified_final="T", verified_pair_id=pid)
            result = replace(outcome("unconfirmed", pid, root=str(root.path)), cause="interrupted",
                             verified_final="T", verified_pair_id=pid, only_receives_from="peer")
            result, lines = _live_result(result, facts, "S", "peer", str(root.path), {})
            device = object.__new__(terminal.TerminalSurface)
            device.descriptor = slave
            device.require_current = lambda: None
            device.clear()
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 12, 80, 0, 0))
            device.draw_result(lines, result, None, "peer")
            return result

        pid = "b" * 32
        with TemporaryDirectory(dir=Path("\x2ftmp").resolve()) as name, ExitStack() as stack, patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attend):
            parent = Path(name)
            if length == 96:
                parent /= "long-root-" * 4
                parent.mkdir()
            home = parent / ("f" * (length - len(str(parent)) - 1))
            self.assertEqual(length, len(str(home)))
            home.mkdir()
            master, slave = pty.openpty()
            stack.callback(os.close, master)
            stack.callback(os.close, slave)
            output = stack.enter_context(os.fdopen(os.dup(slave), "w", buffering=1))
            self.assertNotEqual(output.fileno(), slave)
            self.assertTrue(output.isatty())
            with redirect_stdout(output):
                rc = cli.main(["cross", "pair", "show", "--root", str(home),
                               "--address", "127.0.0.1:41327", "--label", "peer"])
            self.assertEqual(0, rc)
            screen = ResultScreen(80, 12)
            transcript = bytearray()
            while select.select([master], [], [], 0.1)[0]:
                transcript.extend(os.read(master, 8192))
            screen.write(transcript.decode())
            if length == 36:
                self.assertTrue(screen.visible('Paired here with "peer".'))
                self.assertTrue(screen.visible("floati cross status --root " + str(home)))
            else:
                self.assertTrue(screen.visible('Paired here with "peer".'))
                self.assertTrue(screen.visible("No reply was saved here. The other machine may have saved this pair."))
                self.assertTrue(screen.visible("floati cross status --root " + str(home)))
            self.assertTrue(screen.visible("Pair ID: " + pid))
            self.assertTrue(screen.visible("floati cross unpair --root " + str(home) + " --pair-id " + pid))
            self.assertNotIn(b"artifact_version", transcript, "a person got the raw record under the result")

    def test_a_pipe_gets_the_record_and_a_terminal_only_when_nothing_was_shown(self):
        from contextlib import redirect_stdout
        from dataclasses import replace
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from floati import cli, cross_pair_adapter as adapter
        from floati.cross_pair import Diagnostic, outcome

        def attend(*args, **kwargs):
            adapter._attended.get()["shown"] = shown
            return result

        with TemporaryDirectory() as home, patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attend):
            root = Path(home) / "fleet"
            root.mkdir()
            for result in (
                replace(outcome("absent"), cause="cross_pairing_timeout", phase="final_S_frame",
                        advisory="absent_after_return_shown", diagnostic=Diagnostic("other", 1, None)),
                replace(outcome("absent"), cause="cross_pairing_code_mismatch",
                        remedy='Check "this" machine.', destination="example:22"),
                replace(outcome("unknown"), cause="cross_pairing_timeout", phase="ceremony"),
            ):
                codes = set()
                for terminal, shown in ((False, True), (True, False), (True, True)):
                    out = StringIO()
                    out.isatty = lambda: terminal
                    with redirect_stdout(out):
                        codes.add(cli.main(["cross", "pair", "join", "--root", str(root),
                                            "--address", "127.0.0.1:41327", "--label", "peer"]))
                    if terminal and shown:
                        self.assertEqual("", out.getvalue())
                    elif terminal and result.destination:  # A refusal has words of its own.
                        self.assertIn('Check "this" machine.', out.getvalue())
                    else:
                        self.assertEqual(result.state, json.loads(out.getvalue())["evidence"]["state"])
                self.assertEqual(1, len(codes), "the exit code changed with the reader")

    def test_result_budget_includes_actual_stdout(self):
        from contextlib import nullcontext, redirect_stdout
        from io import StringIO
        from math import ceil
        from pathlib import Path
        import shlex
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from floati import cli, cross_pair_adapter as adapter, cross_pair_surface as terminal
        from floati.cross_pair import Pairing, outcome

        pid = "a" * 32
        ordinary = "/fixture/it's a parent/fleet"
        long_root = "\x2ftmp/" + ("b" * 200 + "/") * 2 + "fleet-a"
        wide = "\x2ftmp/" + "界" * 45 + "/fleet"
        restriction = "You can send only while the other machine is connected here."

        def attended(root, services, *, role, selection, **kwargs):
            device = object.__new__(terminal.TerminalSurface)
            device.descriptor = 51
            device.require_current = lambda: None
            device.confirm_transport = lambda *args: True
            backend = Mock(root=path)
            backend.exclusive.return_value = nullcontext()
            backend.open.return_value = SimpleNamespace(enable_id="a" * 32)

            def finish(opening):
                from dataclasses import replace
                nonlocal settled
                settled = True
                paired = state in ("unconfirmed", "seen", "reported")
                result = outcome(state, pid if paired else None, root=path)
                return replace(result, only_receives_from=label if paired and role == "S" else None)

            def compare(*args):
                facts = args[-2]
                if reply:
                    facts.verified_final = "T" if role == "S" else "S"
                    facts.verified_pair_id = pid
                if role == "T":
                    facts.return_shown = True
                if state == "unconfirmed" and reply:
                    raise KeyboardInterrupt
                if state == "unknown" and not reply:
                    args[6]._frame("S", [], "peer", "", [], ["x" * 70], "", "")

            backend.finish.side_effect = finish
            pair = Pairing(backend)
            pair._compare_and_commit = compare
            return pair.run(role, device, lambda *args: Mock(), label=label, address="", label_hint="peer",
                            transport=selection)

        def size(fd):
            if not settled:
                return 70, 24
            if not width:
                raise OSError
            return width, height

        def observe(fd, text):
            if settled and not text.startswith("\x1b"):
                body.extend(text.splitlines())

        cases = [(80, 24, path, length, "unconfirmed", True, True)
                 for path in ("/absolute/fleet", ordinary, "\x2ftmp/" + "a"*120 + "/fleet-a", long_root, wide)
                 for length in (4, 64)]
        cases += [(80, 12, ordinary, 4, "unconfirmed", True, True),
                  (80, 19, ordinary, 4, "unconfirmed", False, True),
                  (80, 12, long_root, 4, "unconfirmed", True, True),
                  (80, 10, wide, 4, "unconfirmed", True, True),
                  (80, 8, ordinary, 64, "seen", True, True),
                  (80, 7, ordinary, 64, "reported", True, True),
                  (70, 4, ordinary, 4, "unknown", False, True),
                  (70, 4, ordinary, 4, "unknown", False, False),
                  (69, 4, ordinary, 4, "unknown", False, True),
                  (80, 7, ordinary, 4, "unknown", True, True),
                  (80, 6, ordinary, 4, "absent", False, True),
                  (80, 6, ordinary, 4, "absent", True, True),
                  (30, 2, ordinary, 4, "unconfirmed", True, True),
                  (0, 0, ordinary, 4, "unconfirmed", True, True),
                  (80, 0, ordinary, 4, "unconfirmed", True, True)]
        with TemporaryDirectory() as name, patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attended), patch.object(terminal.termios, "tcflush"),\
             patch.object(terminal, "_say", observe),\
             patch.object(terminal, "os", SimpleNamespace(get_terminal_size=size)):
            home = Path(name).resolve() / "fleet"
            home.mkdir()
            for width, height, path, length, state, reply, shared in cases:
                with self.subTest(size=(width, height), root_length=len(path), length=length,
                                  state=state, reply=reply, shared=shared):
                    label = "x" * length
                    settled, body = False, []
                    verb = "join" if state in ("absent", "reported") else "show"
                    out = StringIO()
                    out.isatty = lambda: shared
                    with redirect_stdout(out):
                        rc = cli.main(["cross", "pair", verb, "--root", str(home),
                                       "--address", "127.0.0.1:41327", "--label", label])
                    self.assertEqual(35 if state in ("unknown", "absent") else 0, rc)
                    if shared and body:
                        self.assertEqual("", out.getvalue())
                        evidence = dict(verified_pair_id=pid)
                    else:
                        evidence = json.loads(out.getvalue())["evidence"]
                        self.assertEqual(state, evidence["state"])
                    if reply:
                        self.assertTrue(evidence["verified_pair_id"] == pid)
                    commands = {"floati cross status --root " + shlex.quote(path),
                                'floati cross status --root "$PWD"'}
                    remove = "floati cross unpair --root " + shlex.quote(path) + " --pair-id " + pid
                    commands.add(remove)
                    printed = [line.strip() for line in body if "floati cross " in line]
                    self.assertTrue(set(printed) <= commands, "orphan command")
                    if not width or not height:
                        self.assertFalse(printed)
                        continue
                    available = height - 1
                    used = sum(max(1, ceil((len(line) + line.count("界")) / width)) for line in body)
                    self.assertLessEqual(used, max(0, available), "physical overflow")
                    if available <= 0:
                        continue
                    self.assertTrue(body)
                    if available == 1:
                        self.assertEqual(1, len(body))
                        continue
                    if state == "unconfirmed":
                        self.assertTrue(body[0].startswith("Paired here"))
                        self.assertIn("Pair ID: " + pid, body)
                        if height == 24 or (height == 12 and path == ordinary):
                            self.assertIn(remove, printed)
                        if height == 24 and length == 64 and path == long_root:
                            self.assertIn("No reply was saved here. The other machine may have saved this pair.", body)
                            self.assertIn('"Nothing was paired here" means remove this pair here before trying again.', body)
                        if height == 12 and path == ordinary:
                            self.assertIn("floati cross status --root " + shlex.quote(path), printed)
                            self.assertIn(restriction, body)
                        if height == 12 and path == long_root:
                            self.assertIn(remove, printed)  # There is room for it now that no record follows.
                        if not reply:
                            self.assertIn("No reply came back. The other machine may have saved this pair.", body)
                    elif state == "unknown":
                        self.assertIn("Floati cannot tell whether this machine saved the pairing.", body)
                        self.assertNotIn(remove, printed)
                        if not shared:
                            self.assertIn("The pairing instructions do not fit in this terminal.", body)
                    elif state == "absent":
                        self.assertTrue(any("saved its side" in line if reply else "paired alone" in line for line in body))
                    else:
                        self.assertTrue(body[0].startswith("Paired here"))
                        self.assertIn("Pair ID: " + pid, body)

    def test_final_screen(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_pair_surface as terminal
        from floati.cross_pair_storage import AttendedBackend
        from tests import cross_pair_fixtures as fixtures

        finish = AttendedBackend.finish
        surfaces = {}
        samples = []

        class Surface(fixtures.FixtureSurface):
            def confirm_transport(self, role, selection, deadline):
                surfaces[role] = self
                return super().confirm_transport(role, selection, deadline)

        def settle(backend, opening):
            result = finish(backend, opening)
            surface = surfaces[opening.role]
            screen = surface.screen = ResultScreen(80, 24)
            device = object.__new__(terminal.TerminalSurface)
            device.descriptor = screen
            device.require_current = lambda: None
            surface.clear = device.clear

            def display(text):
                surface.visible = text
                device.draw(text)

            surface.draw = display
            if hasattr(device, "draw_result"):
                def deliver(lines, *args):
                    surface.visible = "\n".join(lines)
                    device.draw_result(lines, *args)
                surface.draw_result = deliver
            return result

        def measure(end, artifact):
            screen = end.surface.screen
            self.assertEqual(1, screen.clears)
            pid = end.result.pair_id
            state = end.result.state
            rows = screen.y + screen.scrolls - 1
            starts = end.surface.visible.splitlines()[0]
            before = screen.visible(starts)
            screen.write(artifact)
            after = screen.visible(starts)
            if state == "unconfirmed":
                self.assertTrue(screen.visible("Pair ID: " + pid), "missing local ID")
                self.assertTrue(screen.visible("This machine can send to peer only while peer is connected here."))
                self.assertTrue(screen.visible(end.result.remedy), "missing full unpair command")
                self.assertTrue(screen.visible("floati cross status --root " + end.result.remedy.split(
                    "--root ")[1].split(" --pair-id")[0]), "missing full status command")
                words = " ".join(" ".join(screen.rows).split())
                self.assertTrue("Check the other screen you just used." in words)
                self.assertTrue("If you cannot match that result to this attempt, the other side is still unknown." in words)
                self.assertTrue(screen.visible('floati cross status --root "$PWD"'))
            samples.append((end.role, state, rows, len(artifact) - 1, before, after,
                            screen.visible(pid) if pid else None))
            if state in ("seen", "reported"):
                self.assertTrue(before and after and screen.visible(pid), "success scrolled")

        with patch.object(fixtures, "FixtureSurface", Surface), patch.object(AttendedBackend, "finish", settle),\
             patch.object(terminal.termios, "tcflush"), patch.object(terminal, "_say", ResultScreen.write),\
             patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (80, 24))),\
             patch.object(self, "measure", measure, create=True):
            self.test_installed_seen_publication_boundary()
        for row in samples:
            if row[1] == "unconfirmed":
                with self.subTest(rows=row[2], artifact_cells=row[3]):
                    self.assertTrue(row[4] and row[5] and row[6], "outcome or ID scrolled")

    def test_same_folder_recovery_after_restart(self):
        """The final screen's command, run in the same folder: a removal command only for a pair with all four proofs."""
        from contextlib import nullcontext, redirect_stdout
        from io import StringIO
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cli, cross_optin, cross_pair_surface as terminal
        from floati.cross_gate import GateImage, replace_gate
        from floati.cross_keystore import FixtureStore, WriteOutcome
        from floati.cross_pair import _live_result, _Testimony, outcome
        from floati.root import FloatiRoot
        from tests import test_cross_optin as optin

        case = optin.InstalledPairingTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        path = case.directory / "Kim's fleet." / ("a" * 190) / ("b" * 190) / "fleet-a"
        path.mkdir(mode=0o700, parents=True)
        case.install, case.units, store = case.directory / "install", case.directory / "units", FixtureStore()
        (case.install / ".floati-install").mkdir(mode=0o700, parents=True)
        root, pid = FloatiRoot.open_direct_home(path), "a" * 32
        self.assertEqual(0, case.turn(root, store, "enable")[0])
        _, owner = case.paired(root, store, "peer", pair_id=pid)

        result = outcome("unconfirmed", pid, root=str(path))
        _, lines = _live_result(result, _Testimony(), "S", "peer", str(path), {})
        device = object.__new__(terminal.TerminalSurface)
        device.require_current = lambda: None
        device.descriptor = screen = ResultScreen(80, 8)
        with patch.object(terminal, "_say", ResultScreen.write),\
             patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (80, 8))):
            device.draw_result(lines, result, None, "peer")
        self.assertTrue(screen.visible("In this same Floati folder, check what was saved here."))
        command = next(row for row in screen.rows if row.startswith("floati cross status"))
        self.assertEqual('floati cross status --root "$PWD"', command)
        argv = subprocess.check_output(["/bin/sh", "-c", "printf '%s\\0' " + command], cwd=path).decode().split("\0")

        def read(testimony):
            out, opened = StringIO(), []

            def backend(root, *_):
                opened.append(root.path)
                return store, case.installed(store, root)

            with patch.object(cross_optin, "open_backend", backend), testimony, redirect_stdout(out):
                self.assertEqual(0, cli.main(argv[1:-1]))
            self.assertEqual([path], opened)
            row, = json.loads(out.getvalue())["evidence"]["pairs"]
            self.assertEqual(("published", pid), (row["state"], row["pair_id"]))
            return row

        row = read(case.identity(root, store, owner))
        self.assertEqual({"store_item", "files", "gate"}, {k for k, v in row["material"].items() if v == "present"})
        self.assertIn(result.remedy, row["copy"])
        # The same three parts without a verified activation, then the files alone.
        row = read(nullcontext())
        self.assertEqual({"present"}, set(row["material"].values()))
        self.assertNotIn("floati cross", row["copy"])
        journal = case.journal(root, store)
        image = GateImage.decode(journal.storage.read("gate-state"))
        replace_gate(journal.storage, image, image.retire(pid))
        self.assertIs(WriteOutcome.APPLIED, store.replace(f"pair/{pid}", b"independent pair item", None))
        row = read(case.identity(root, store, owner))
        self.assertEqual({"files"}, {k for k, v in row["material"].items() if v == "present"})
        self.assertNotIn("floati cross", row["copy"])

    def test_final_commands_dispatch_on_the_exact_root(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        import shlex
        import subprocess
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cli, cross_pair_installed as installed, cross_pair_surface as terminal
        from floati.cross_pair import _live_result, _Testimony, outcome
        from tests import cross_pair_fixtures as fixtures

        with TemporaryDirectory() as home:
            parent = Path(home).resolve() / "Kim's fleet."
            valid = parent / "fleet-a"
            valid.mkdir(parents=True)
            pair = "a" * 32
            temporary = SimpleNamespace(name=str(valid), cleanup=lambda: None)
            with patch.object(fixtures, "TemporaryDirectory", return_value=temporary),\
                 fixtures.JournalFixture() as fixture, patch.object(installed, "_backend") as backend,\
                 patch.object(installed, "PairMaterial") as material:
                fixture.seed_pair(pair, "peer")
                fixture.journal.installed_effects = None
                backend.return_value = None, fixture.journal
                material.return_value.observe.return_value = {"files": "absent"}
                material.return_value.dispose.return_value = {"files": "absent"}
                for root in (parent / "fleet.", valid):
                    result = outcome("unconfirmed", pair, root=str(root))
                    _, lines = _live_result(result, _Testimony(), "S", "peer", str(root), {})
                    device = object.__new__(terminal.TerminalSurface)
                    device.require_current = lambda: None
                    device.descriptor = screen = ResultScreen(80, 24)
                    with patch.object(terminal, "_say", ResultScreen.write),\
                         patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (80, 24))):
                        device.draw_result(lines, result, None, "peer")
                    for verb in ("status", "unpair"):
                        command = next(line.strip() for line in lines if line.startswith("  floati cross " + verb))
                        self.assertTrue(screen.visible(command), "command missing")
                        self.assertEqual(shlex.quote(str(root)), command.split("--root ")[1].split(" --pair-id")[0])
                        argv = subprocess.check_output(["/bin/sh", "-c", "printf '%s\\0' " + command]).decode().split("\0")
                        self.assertEqual(str(root), argv[4])
                        backend.reset_mock()
                        output = StringIO()
                        with redirect_stdout(output):
                            rc = cli.main(argv[1:-1])
                        evidence = json.loads(output.getvalue())["evidence"]
                        if root != valid:
                            self.assertEqual((20, "direct_home_tenant_invalid"), (rc, evidence["code"]))
                            backend.assert_not_called()
                        else:
                            self.assertEqual(0, rc)
                            self.assertEqual(valid, backend.call_args.args[0].path)
                            if verb == "status":
                                self.assertTrue(evidence["pairs"][0]["pair_id"] == pair)
                            else:
                                self.assertEqual("revoked", fixture.journal.lookup_pair(pair)["state"])

    def test_lost_panel_keeps_the_actual_return_warning(self):
        from unittest.mock import patch
        from floati.cross_pair_surface import _terminal_refusal
        from tests import cross_pair_fixtures as fixtures

        class Surface(fixtures.FixtureSurface):
            def clear(self):
                if self.role == "T" and finished:
                    raise _terminal_refusal()
                super().clear()

            def draw(self, display):
                if self.role == "T" and finished:
                    raise AssertionError("draw after loss")
                super().draw(display)

        class Backend(fixtures.FixturePairBackend):
            def finish(self, opening):
                nonlocal finished
                settled = super().finish(opening)
                if self.role == "T":
                    finished = True
                return settled

        finished = False
        with patch.object(fixtures, "FixtureSurface", Surface):
            _, join = self.invoke("lost_s", backend_type=Backend)
        self.assertTrue(finished)
        self.assertEqual(("degraded", 35), join.disposition)
        self.assertTrue(join.evidence == dict(state="absent", pair_id=None, advisory="absent_after_return_shown"))

    def test_delivery_after_settlement(self):
        from contextlib import nullcontext, redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from floati import cli, cross_pair_adapter as adapter, cross_pair_surface as terminal
        from floati.cross_pair import Pairing, outcome

        def attended(root, services, *, role, selection, **kwargs):
            device = object.__new__(terminal.TerminalSurface)
            device.descriptor = screen
            device.confirm_transport = lambda *args: True
            device.require_current = current
            backend = Mock(root=str(root.path))
            backend.exclusive.return_value = nullcontext()
            backend.open.return_value = SimpleNamespace(enable_id="a" * 32)
            backend.finish.side_effect = finish
            pair = Pairing(backend)
            pair._compare_and_commit = exchange
            return pair.run(role, device, lambda *args: Mock(), label="peer", address="", label_hint="peer",
                            transport=selection)

        def current():
            if lost and finished:
                raise terminal._terminal_refusal()

        def finish(opening):
            nonlocal finished
            finished = True
            return outcome(state, pid if state == "seen" else None)

        def exchange(*args):
            if not lost:
                device = args[6]
                device._frame("S", [], "peer", "", [], ["x" * 70], "", "")
            raise KeyboardInterrupt

        with TemporaryDirectory() as name, patch.object(adapter, "open_pair_services"),\
             patch.object(adapter, "run_attended", attended), patch.object(terminal.termios, "tcflush"),\
             patch.object(terminal, "_say", ResultScreen.write),\
             patch.object(terminal, "os", SimpleNamespace(get_terminal_size=lambda s: (s.width, s.height))):
            directory = Path(name).resolve() / "Kim's fleet." / "fleet-a"
            directory.mkdir(parents=True)
            pid = "b" * 32
            for state, height, lost in (("seen", 24, True), ("unknown", 24, True), ("absent", 24, True),
                                        ("unknown", 24, False), ("unknown", 4, False)):
                with self.subTest(state=state, height=height, lost=lost):
                    finished = False
                    screen = ResultScreen(70, height)
                    out = StringIO()
                    with redirect_stdout(out):
                        rc = cli.main(["cross", "pair", "show", "--root", str(directory),
                                       "--address", "127.0.0.1:41327", "--label", "peer"])
                    self.assertTrue(finished)
                    self.assertEqual(1, len(out.getvalue().splitlines()))
                    artifact = json.loads(out.getvalue())
                    expected = ("degraded", 35) if state == "unknown" else ("ok", 0)
                    self.assertEqual(expected, (artifact["status"], rc))
                    if lost:
                        self.assertEqual(1, screen.clears)
                        self.assertTrue(not any(screen.rows))
                        self.assertTrue(artifact["evidence"] == dict(state=state, cause="interrupted",
                                        pair_id=pid if state == "seen" else None), "lost settled result")
                    else:
                        self.assertTrue(screen.visible("Floati cannot tell whether this machine saved the pairing."))
                        self.assertTrue(screen.visible("The pairing instructions do not fit in this terminal."))
                        self.assertFalse(screen.visible("start pairing again"))

    def test_installed_seen_publication_boundary(self):
        from contextlib import contextmanager
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati.cross_journal import SEAL
        from floati.cross_pair_storage import AttendedBackend
        from tests.cross_pair_fixtures import FixturePairBackend

        class Installed(FixturePairBackend):
            @contextmanager
            def exclusive(self):
                resources = SimpleNamespace(exclusive=super().exclusive)
                self.live = AttendedBackend(self.journal, resources)
                self.root = self.live.root = "/fixture/it's a parent/fleet"
                with self.live.exclusive():
                    yield

            def activate(self, opening, activation, *args):
                self.live.opening = opening
                self.live.record = activation.transport_record(opening)
                super().activate(opening, activation, *args)

            def observe(self, opening, activation):
                publish = self.journal.record_pair_seen
                rename = self.storage.rename

                def barrier(source, target):
                    if cut == "pending" and target == SEAL:
                        raise KeyboardInterrupt
                    return rename(source, target)

                def record(*args, **kwargs):
                    if cut in ("before", "stale_true"):
                        raise KeyboardInterrupt
                    with patch.object(self.storage, "rename", barrier):
                        result = publish(*args, **kwargs)
                    if cut == "after":
                        assert result.status == "committed"
                        raise KeyboardInterrupt
                    return result

                with patch.object(self.journal, "record_pair_seen", record):
                    self.live.observe(opening, activation)

            def finish(self, opening):
                if self.role == "S" and cut == "stale_true":
                    self.live.seen = True
                read = self.journal.read_committed
                views = []

                def capture(*args, **kwargs):
                    view = read(*args, **kwargs)
                    views.append(view)
                    return view

                with patch.object(self.journal, "read_committed", capture):
                    settled = self.live.finish(opening)
                assert len(views) == 1, "settlement must read once"
                self.pending = views[0].pending
                self.observed = any(row["kind"] == "cross_pair_seen" for row in views[0].records)
                return settled

        direction = ("\nThis machine can send to peer only while peer is connected here."
                     "\nTo send from here at any time, pair once more with the other machine showing"
                     "\nthe code, and give that pair its own label.")
        for cut in ("after", "before", "pending", "success", "lost_t", "stale_true"):
            with self.subTest(cut=cut):
                show, join = self.invoke("lost_t" if cut == "lost_t" else "success", backend_type=Installed)
                pid = join.result.pair_id
                self.assertTrue(pid and join.evidence == dict(state="reported", pair_id=pid,
                                peer_reported_commit=True, verified_final="S", verified_pair_id=pid), "join evidence")
                self.assertEqual(("ok", 0), join.disposition)
                self.assertTrue(join.surface.visible == (
                    'Paired here with "peer".\nThe other machine said it saved the pairing first.\n'
                    'Check its screen for "Paired here" and this pair ID.\nPair ID: ' + pid), "join result")
                seen = cut in ("after", "success")
                self.assertEqual(seen, show.backend.observed)
                self.assertEqual(cut == "pending", show.backend.pending)
                state = "unknown" if cut == "pending" else "seen" if seen else "unconfirmed"
                with self.subTest(check="settled state"):
                    self.assertEqual(state, show.result.state)
                expected = dict(state=state, pair_id=None if cut == "pending" else pid)
                if cut != "lost_t":
                    expected.update(verified_final="T", verified_pair_id=pid)
                    if cut != "success":
                        expected.update(cause="interrupted")
                with self.subTest(check="artifact"):
                    self.assertTrue(expected == show.evidence, "show evidence")
                self.assertEqual(("degraded", 35) if cut == "pending" else ("ok", 0), show.disposition)
                root = "'/fixture/it'\"'\"'s a parent/fleet'"
                if seen:
                    self.assertTrue(show.surface.visible == (
                        'Paired here with "peer".\nThe other machine answered after this machine saved the pairing.\n'
                        'Check its screen for "Paired here" and this pair ID.\nPair ID: ' + pid + direction),
                        "saved answer result")
                elif cut == "pending":
                    self.assertTrue(show.surface.visible == (
                        "Floati cannot tell whether this machine saved the pairing.\nCheck what was saved here:\n"
                        f"  floati cross status --root {root}\n"
                        "If the result is still uncertain, check the other machine's screen too.\n"
                        "Its answer can tell you only what was saved there.\n"
                        f"Floati cannot tell whether the answer was saved here.\nPair ID: {pid}"), "pending answer")
                else:
                    self.assert_unconfirmed(show, cut != "lost_t", direction=direction, root=root)

    def test_installed_seen_requires_the_exact_activation(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from floati.cross_authority import Capability
        from floati.cross_pair_storage import AttendedBackend, unpair
        from tests.cross_pair_fixtures import JournalFixture, seed_activation

        with JournalFixture() as fixture:
            journal = fixture.journal
            backend = AttendedBackend(journal, SimpleNamespace(exclusive=nullcontext))
            backend.root = "/absolute/fleet"

            def settle(opening, activation):
                with backend.exclusive():
                    backend.opening, backend.record = opening, activation
                    return backend.finish(opening).state

            first = fixture.charges.open("S")
            old = seed_activation(journal, first, "1" * 32, "desk")
            receipt = journal.record_pair_seen(first.capability(), old, verify_testimony=lambda row: row == old)
            self.assertEqual("committed", receipt.status)
            self.assertEqual("seen", settle(first, old))
            # Give ordinary compaction real closed openings to reclaim.
            for _ in range(3):
                fixture.charges.close(fixture.charges.open("S"))
            self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"), "explicit")["state"])
            self.assertEqual("seen", settle(first, old))
            self.assertEqual("revoked", unpair(journal, old["pair_id"], "retire").state)
            self.assertEqual("unknown", settle(first, old))
            second = fixture.charges.open("S")
            new = seed_activation(journal, second, "2" * 32, "desk")
            self.assertEqual("unconfirmed", settle(second, new))
            self.assertEqual("unknown", settle(second, dict(new, opening_id=first.opening_id)))
            self.assertEqual("unknown", settle(second, dict(new, label="other")))
            self.assertEqual("unknown", settle(second, dict(new, pair_id="3" * 32)))
            self.assertEqual("unknown", settle(first, old))

    def test_installed_finish_with_legacy_history(self):
        from contextlib import nullcontext
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from floati.cross_pair_storage import AttendedBackend, Opening
        from tests.cross_journal_harness import CrossJournal, TracingStorage
        from tests.test_cross_journal import ENABLE_ONE, _activation, _opened, _optin, _write

        with TemporaryDirectory() as name:
            path = Path(name) / "cross"
            journal = CrossJournal(path, storage=TracingStorage(path))
            journal.create(ENABLE_ONE)
            pair, ceremony = "3" * 32, "4" * 32
            for row in (_optin("enable_complete", None), _opened(ceremony), _activation(pair, ceremony)):
                self.assertEqual("committed", _write(journal, "A", row).status)
            found = journal.lookup_pair(pair)
            self.assertEqual("legacy_fenced", found["state"])
            backend = AttendedBackend(journal, SimpleNamespace(exclusive=nullcontext))
            with backend.exclusive():
                backend.record = found["activation"]
                backend.opening = Opening(ceremony, backend.record["ceremony_token"], ENABLE_ONE, 1, "S")
                self.assertEqual("unknown", backend.finish(backend.opening).state)

    def test_verified_reply_is_not_local_publication(self):
        for cut in ("stage_sync", "published", "anchor"):
            with self.subTest(cut=cut):
                show, join = self.invoke("success", cut=("T", cut))
                pid = show.result.pair_id
                self.assertTrue(pid and join.evidence.get("verified_pair_id") == pid, "verified ID missing")
                self.assertEqual("S", join.evidence["verified_final"])
                self.assertTrue(join.evidence["peer_reported_commit"])
                self.assertNotIn("advisory", join.evidence)
                if cut == "stage_sync":
                    self.assertIsNone(join.evidence["pair_id"])
                    self.assertEqual("absent", join.evidence["state"])
                    self.assertTrue(join.surface.visible == (
                        "This machine could not save the pairing. Nothing was paired here. "
                        f"The other machine said it saved its side. Check its screen for pair {pid}. "
                        "If it shows that pair saved, use its unpair command there before trying again."),
                        "specific failed-save remedy")
                else:
                    self.assertEqual(("degraded", 35), join.disposition)
                    self.assertEqual("unknown", join.evidence["state"])
                    self.assertTrue(join.surface.visible == (
                        "Floati cannot tell whether this machine saved the pairing.\nCheck what was saved here:\n"
                        "  floati cross status --root '/fixture/it'\"'\"'s a fleet'\n"
                        "If the result is still uncertain, check the other machine's screen too.\n"
                        "Its answer can tell you only what was saved there.\n"
                        f"The other machine said it saved its side.\nPair ID: {pid}"), "unknown save")

    def test_answer_received_but_not_recorded(self):
        from tests.cross_pair_fixtures import FixturePairBackend

        class NoSeen(FixturePairBackend):
            def observe(self, opening, activation):
                raise OSError("fixture")

        show, _ = self.invoke("success", backend_type=NoSeen)
        self.assert_unconfirmed(show, True)

    def test_incomplete_draw_and_early_close(self):
        from unittest.mock import patch
        from tests.cross_pair_fixtures import FixtureSurface
        draw = FixtureSurface.draw

        def failed(surface, display):
            if display.startswith("Return code "):
                raise EOFError
            draw(surface, display)

        with patch.object(FixtureSurface, "draw", failed):
            for case in ("success", "wrong_leaf"):
                _, join = self.invoke(case)
                self.assertNotIn("advisory", join.evidence)
                self.assertFalse("paired alone" in join.surface.visible)
                self.assertEqual("absent", join.result.state)

    def test_unknown_after_return_or_pending_answer_never_claims_absence(self):
        from tests.cross_pair_fixtures import FixturePairBackend
        from floati.cross_pair import outcome

        class Pending(FixturePairBackend):
            def observe(self, opening, activation):
                raise ProtocolRefusal("cross_publication_pending", "private fixture reason")

            def finish(self, opening):
                settled = super().finish(opening)
                return outcome("unknown", settled.pair_id)

        for case in ("lost_s", "success"):
            show, join = self.invoke(case, backend_type=Pending)
            for end in (show, join):
                self.assertEqual(("degraded", 35), end.disposition)
                self.assertNotIn("advisory", end.evidence)
                self.assertFalse(any(word in end.surface.visible for word in (
                    "Nothing was paired here.", "unpair", "paired alone", "private fixture reason")))
            if case == "success":
                self.assertEqual("cross_publication_pending", show.evidence["cause"])
                self.assertTrue("Floati cannot tell whether the answer was saved here." in show.surface.visible)
                self.assertEqual("T", show.evidence["verified_final"])

    def test_interruption_after_display_preserves_cause_and_local_absence(self):
        from unittest.mock import patch
        from tests.cross_pair_fixtures import FixtureChannel
        receive = FixtureChannel.receive

        def interrupted(channel, deadline):
            if channel.sent == ["contribute", "descriptor"]:
                if getattr(channel, "descriptor_read", False):
                    raise KeyboardInterrupt
                channel.descriptor_read = True
            return receive(channel, deadline)

        with patch.object(FixtureChannel, "receive", interrupted):
            _, join = self.invoke("success")
        self.assertTrue(join.surface.visible == "Stopped. Nothing was paired here. "
                        "The other machine may have paired alone. " + self.check_other, "interrupt order")
        self.assertEqual("interrupted", join.evidence["cause"])
        self.assertEqual("absent_after_return_shown", join.evidence["advisory"])

    def test_early_channel_timeout_is_not_a_deadline(self):
        from unittest.mock import patch
        from tests.cross_pair_fixtures import FixtureChannel
        receive = FixtureChannel.receive

        def early(channel, deadline):
            if channel.sent and channel.sent[-1] == "descriptor":
                raise TimeoutError
            return receive(channel, deadline)

        with patch.object(FixtureChannel, "receive", early):
            for end in self.invoke("success"):
                self.assertNotEqual("cross_pairing_timeout", end.evidence.get("code"))
                self.assertNotIn("advisory", end.evidence)


    def test_spent_comparison_uses_the_selected_destination(self):
        from unittest.mock import patch
        from tests.cross_pair_fixtures import FixtureSurface
        read = FixtureSurface.read_code
        from floati.cross_pair import Pairing
        run = Pairing.run

        def choose(pair, side, *args, **kwargs):
            if side == "T" and case == "strict":
                kwargs["transport"].pop("alias")
                kwargs["transport"]["mode"] = "strict"
            return run(pair, side, *args, **kwargs)

        for role, case in (("S", "success"), ("T", "success"), ("T", "transport"), ("T", "strict")):
            def wrong(surface, deadline):
                value = read(surface, deadline)
                if surface.role != role:
                    return value
                return ("1" if value[0] == "0" else "0") + value[1:]

            with self.subTest(role=role, case=case), patch.object(FixtureSurface, "read_code", wrong),\
                 patch.object(Pairing, "run", choose):
                show, join = self.invoke("transport" if case == "strict" else case)
                local = show if role == "S" else join
                self.assertEqual(1, local.surface.reads)
                self.assertEqual(("refused", 20), local.disposition)
                self.assertEqual("absent", local.evidence["state"])
                self.assertEqual("cross_pairing_code_mismatch", local.evidence["code"])
                self.assertEqual(local.evidence["code"], local.evidence["cause"])
                self.assertIsNone(local.evidence["pair_id"])
                if role == "S":
                    retry = ("Either it was mistyped, or it came from a different pairing's screen. "
                             "Check the other machine's screen too. Start a new pairing.")
                    self.assertEqual("absent_after_return_shown", join.evidence["advisory"])
                else:
                    retry = ("Either it was mistyped, or this machine is connected to something other than the "
                             "screen you read. Floati cannot tell which. Start a new pairing and type carefully. "
                             "If it fails to match a second time, stop. ")
                    if case in ("transport", "strict"):
                        retry += "Check that the SSH destination you chose is the machine you mean before trying again."
                        expected = "private-studio" if case == "transport" else "desk.example:2202"
                        self.assertTrue(local.evidence["destination"] == expected, "wrong SSH destination")
                    else:
                        retry += "Check that Fixture.Example:04321 is the machine you mean before trying again."
                self.assertTrue(local.evidence["remedy"] == retry, "wrong mismatch remedy")
                self.assertTrue(local.surface.visible == "That code does not match. Nothing was paired here. " + retry,
                                "wrong spent comparison text")

    def test_known_refusals_and_uncertain_settlement(self):
        from tests.cross_pair_fixtures import FixturePairBackend
        from floati.cross_pair import outcome
        for cause, reason, act in (
            ("cross_pairing_self", "Both ends are the same Floati root, or one is a copy of the other. "
             "A root cannot pair with itself.", "Choose two different roots and start again."),
            ("cross_pairing_protocol", "The other end did not follow the pairing exchange.",
             "Nothing you typed caused this. Check that both machines run the same Floati version."),
        ):
            class Refusing(FixturePairBackend):
                def stage(self, opening):
                    super().stage(opening)
                    raise ProtocolRefusal(cause, "untrusted text")

                def finish(self, opening):
                    result = super().finish(opening)
                    return result if self.role == "S" else outcome("unknown")

            with self.subTest(cause=cause):
                show, join = self.invoke("success", backend_type=Refusing)
                self.assertEqual(("refused", 20), show.disposition)
                self.assertTrue(show.surface.visible == f"{reason} Nothing was paired here. {act}", "refusal order")
                self.assertEqual(cause, show.evidence["code"])
                self.assertEqual(act, show.evidence["remedy"])
                self.assertEqual(("degraded", 35), join.disposition)
                self.assertNotIn("remedy", join.evidence)
                self.assertFalse("Nothing was paired" in join.surface.visible)

    def test_installed_reply_deadlines(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_lan_tls as io
        from floati.cross_pair import Diagnostic
        from tests.cross_pair_fixtures import FixtureChannel

        from floati.cross_pair import Pairing, outcome
        from tests.cross_pair_fixtures import FixturePairBackend
        run = Pairing.run

        def capped(pair, side, *args, **kwargs):
            if side == "T" and case == "ceremony":
                kwargs["expires"] = pair.clock() + 90
            return run(pair, side, *args, **kwargs)

        class Settlement(FixturePairBackend):
            def finish(self, opening):
                settled = super().finish(opening)
                return outcome("unknown") if case == "unknown" else settled

        def receive_started(channel, deadline):
            now = [deadline - 100]
            partial = case in ("partial", "outer")
            if case == "outer":
                now[0] = deadline - 5

            class Script:
                def settimeout(self, seconds):
                    self.end = now[0] + seconds

                def recv(self, size):
                    nonlocal partial
                    if partial:
                        partial = False
                        return b"\0"
                    if case == "owner":
                        raise ProtocolRefusal("cross_panel_unavailable", "fixture")
                    if case == "eof":
                        return b""
                    now[0] = self.end - (0.1 if case == "early" else 0)
                    raise TimeoutError

                def outcome(self, limit):
                    now[0] = deadline + 1  # Diagnostic collection is not read time.
                    return Diagnostic("other", 1, None)

            stream = Script()
            runtime = SimpleNamespace(require=lambda: None)
            stream.stream = stream
            adapter = (io.SshPairChannel(stream, None, None, runtime) if ssh else
                       io.LanPairChannel(stream, "T", None, None, runtime))
            with patch.object(io, "monotonic", lambda: now[0]):
                return adapter.receive_started(deadline)

        for ssh in (True, False):
            for case in ("partial", "silent", "outer", "early", "eof", "ceremony", "unknown", "owner"):
                with self.subTest(ssh=ssh, case=case), patch.object(
                        FixtureChannel, "receive_started", receive_started, create=True), patch.object(
                            Pairing, "run", capped):
                    _, join = self.invoke("lost_s", backend_type=Settlement)
                    e = join.evidence
                    if case == "unknown":
                        self.assertEqual(("degraded", 35), join.disposition)
                        self.assertEqual("unknown", e["state"])
                        self.assertEqual("final_S", e["phase"])
                        self.assertNotIn("advisory", e)
                        continue
                    self.assertEqual("absent_after_return_shown", e["advisory"])
                    self.assertEqual("absent", e["state"])
                    if ssh and case != "owner":
                        self.assertEqual({"class": "other", "exit_status": 1, "signal": None}, e["diagnostic"])
                    else:
                        self.assertNotIn("diagnostic", e)
                    if case == "owner":
                        self.assertEqual("cross_panel_unavailable", e["cause"])
                    if case in ("early", "eof", "owner"):
                        self.assertEqual(("degraded", 35), join.disposition)
                        self.assertNotIn("phase", e)
                        prefix = "Nothing was paired here. The other machine may have paired alone. "
                    else:
                        self.assertEqual(("no_result", 32), join.disposition)
                        self.assertEqual("cross_pairing_timeout", e["code"])
                        phase = {"partial": "final_S_frame", "ceremony": "ceremony"}.get(case, "final_S")
                        self.assertEqual(phase, e["phase"])
                        self.assertEqual(e["code"], e["cause"])
                        prefix = ("The other machine did not answer in time. Nothing was paired here. "
                                  "It may have paired alone. ")
                    self.assertTrue(join.surface.visible == prefix + self.check_other, "wrong final wait explanation")

    def test_only_expired_listener_wait_reports_no_join(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_pair_adapter as adapter, cross_pair as pairing
        run = pairing.Pairing.run

        def connect(selected, deadline):
            def wait(*args):
                now[0] = deadline
                return [], [], []

            if not listening:
                now[0] = deadline
                raise TimeoutError
            services = SimpleNamespace(pair_listener=lambda *a: nullcontext((None, None, None)),
                                       own_pair_carrier=lambda *a: nullcontext())
            surface = SimpleNamespace(show_wait=lambda *a: None)
            connection = SimpleNamespace(services=services, surface=surface)
            with patch.object(adapter, "select", SimpleNamespace(select=wait)),\
                 patch.object(adapter, "remaining", lambda end: end - now[0] if end > now[0] else expire()):
                return adapter.PairConnection._accept_direct(connection, None, selected, deadline)

        def expire():
            raise TimeoutError

        def replace_connect(pair, side, surface, original, **kwargs):
            if side == "T":
                return run(pair, side, surface, lambda *args: expire(), **kwargs)
            return run(pair, side, surface, connect, **kwargs)

        for listening in (False, True):
            now = [0]
            with patch.object(pairing.Pairing, "run", replace_connect),\
                 patch.object(pairing, "monotonic", lambda: now[0]):
                show, _ = self.invoke("success")
                self.assertEqual(("no_result", 32), show.disposition)
                self.assertEqual("join" if listening else "connect", show.evidence["phase"])
                self.assertEqual(listening, "No machine joined" in show.surface.visible)

    def test_local_input_deadlines(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from floati import cross_pair_surface as editor, cross_pair as pairing, cross_lan_tls as io
        from tests.cross_pair_fixtures import FixtureSurface
        read = FixtureSurface.read_code
        confirm = FixtureSurface.confirm_transport

        run = pairing.Pairing.run

        def capped(pair, side, *args, **kwargs):
            if case == "cap":
                kwargs["expires"] = pair.clock() + 90
            return run(pair, side, *args, **kwargs)

        def script(surface, deadline, route):
            pending = list({"partial": b"!", "submitted": b"!\n", "boundary": b"!\n", "cap": b"!"}.get(case, b""))
            now[0] = deadline - 2

            def ready(*args):
                if not pending:
                    now[0] = deadline
                return ([1] if pending else [], [], [])

            def take(*args):
                if case == "boundary" and len(pending) == 1:
                    now[0] = deadline
                return bytes([pending.pop(0)])

            terminal = object.__new__(editor.TerminalSurface)
            terminal.descriptor = 1
            terminal.require_current = lambda: None
            terminal.draw = lambda display: None
            terminal._restore = lambda prior: None
            terminal._frame = lambda *args, **kwargs: ""
            terminal._comparison = (surface.role,)
            attrs = [0, 0, 0, 0, 0, 0, [0] * 32]
            with patch.object(editor, "os", SimpleNamespace(read=take)),\
                 patch.object(editor, "select", SimpleNamespace(select=ready)),\
                 patch.object(editor.termios, "tcgetattr", return_value=attrs),\
                 patch.object(editor.termios, "tcsetattr"), patch.object(io, "monotonic", lambda: now[0]),\
                 patch.object(pairing, "monotonic", lambda: now[0]):
                if route:
                    return terminal.confirm_transport(surface.role, surface.transport, deadline)
                if case == "untouched":
                    pending.extend(b"!\x04")
                    with self.assertRaises(EOFError):
                        terminal._comparison_entry((surface.role,), deadline)
                return terminal.read_code(deadline)

        def enter(surface, deadline):
            if surface.role != role:
                return read(surface, deadline)
            if case == "unknown":
                now[0] = deadline
                raise TimeoutError
            return script(surface, deadline, False)

        def select_route(surface, side, choice, deadline):
            result = confirm(surface, side, choice, deadline)
            if case == "route":
                return script(surface, deadline, True) if surface.role == role else False
            return result

        for role in "ST":
            for case in ("route", "untouched", "partial", "submitted", "boundary", "cap", "unknown"):
                now = [0]
                with self.subTest(role=role, case=case), patch.object(FixtureSurface, "read_code", enter),\
                     patch.object(FixtureSurface, "confirm_transport", select_route),\
                     patch.object(pairing.Pairing, "run", capped), patch.object(pairing, "monotonic", lambda: now[0]):
                    show, join = self.invoke("success")
                    local = show if role == "S" else join
                    self.assertEqual(("no_result", 32), local.disposition)
                    expected_phase = {"route": "route", "cap": "ceremony"}.get(case, "comparison")
                    self.assertEqual(expected_phase, local.evidence["phase"])
                    cause = {"route": "Time ran out before you confirmed the connection.", "unknown": "Time ran out.",
                             "untouched": "Time ran out before a code was typed."}.get(
                                 case, "Time ran out before a complete code was entered.")
                    self.assertTrue(local.surface.visible == cause + " Nothing was paired here. "
                                    "Start again when you can reach both machines.", "wrong local timeout explanation")


class PairCeremonyTests(unittest.TestCase):
    def test_each_machine_receipts_its_own_attended_route_and_keeps_the_alias_off_wire(self):
        from tests.cross_pair_fixtures import run_pair
        from floati.cross_dial import TransportGrant
        from floati.cross_pair_codes import grant_panel_digest

        receipt = "7e3174fa540286e6ed42a34bd63b3a0a9a7472b15c6250181910c41f8efe2ba4"
        self.assertEqual("0511e15e07ac476594b5a2fdb186cd378b42a1d4683dbe09dcf8c89d8a26a947",
                         grant_panel_digest("S", receipt, ["builder-a"], []))
        self.assertEqual("56d142605eebb2d654d312074c4cdbb9c07ad2ef6c3618ac1425ad9c4cbf7782",
                         grant_panel_digest("T", receipt, ["builder-b"], []))

        show, join = run_pair("launcher")
        self.assertEqual(("absent", "absent"), (show.result.state, join.result.state))
        # The side that typed the path learns why. The other learns what it always did, and neither the path
        # the peer stated nor the one typed here is repeated.
        self.assertIn("That machine's Floati is not at the launcher path you typed.", join.surface.captured[-1])
        self.assertNotIn("launcher", show.surface.captured[-1])
        self.assertNotIn("/opt/", join.surface.captured[-1])

        show, join = run_pair("transport")
        self.assertEqual(("seen", "reported"), (show.result.state, join.result.state))
        self.assertEqual({"name": "ssh", "mode": "relay"}, show.active["transport"])
        self.assertEqual("private-studio", TransportGrant.from_activation(join.active).target.alias)
        self.assertEqual(show.active["transcript_receipt_digest"], join.active["transcript_receipt_digest"])
        for end in (show, join):
            self.assertEqual(2, end.active["schema_version"])
            self.assertNotIn(b"private-studio", b"".join(end.channel.transport_frames))
        self.assertNotIn("private-studio", repr(show.active))

    def test_direct_pair_keeps_each_selected_address_local(self):
        import socket
        from time import monotonic
        from types import SimpleNamespace
        from floati.cross_dial import selected_target
        from floati.cross_lan import join_channel
        from floati.cross_lan_tls import LanPairChannel
        from tests.cross_pair_fixtures import run_pair

        # This exchange covers only the public bootstrap frame before TLS possession.
        runtime = SimpleNamespace(require=lambda: None)
        deadline = monotonic() + 5
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as window:
            window.settimeout(5)
            window.bind(("127.0.0.1", 0))
            window.listen(1)
            host, port = window.getsockname()
            selected = selected_target({"name": "direct", "address": f"{host}:{port}"}, "T")
            client = join_channel(selected, deadline, cert=None, key=None, runtime=runtime)
            self.addCleanup(client.close)
            server, _ = window.accept()
            with server:
                showing = LanPairChannel(server, "S", None, None, runtime)
                self.assertEqual({"host": host, "port": port}, showing.accepted_local_address())
                showing.send(b"public fixture commitment", deadline)
                self.assertEqual(b"public fixture commitment", client.receive(deadline))
        show, join = run_pair("direct_transport")
        self.assertEqual(("seen", "reported"), (show.result.state, join.result.state))
        self.assertEqual({"host": "127.0.0.1", "port": 4321}, show.surface.accepted_address)
        self.assertIsNone(join.surface.accepted_address)
        for end, address in ((show, "127.0.0.1:0"), (join, "Fixture.Example:04321")):
            self.assertEqual({"name": "direct", "address": address}, end.active["transport"])
            self.assertNotIn(address.split(":")[0].encode(), b"".join(end.channel.transport_frames))

    def test_published_activation_cannot_recover_with_changed_pair_material(self):
        from tests.cross_pair_fixtures import run_pair

        for role in ("S", "T"):
            for fault in ("item_missing", "item_other_scope", "files_changed", "gate_changed"):
                with self.subTest(role=role, fault=fault):
                    s, t = run_pair("success", cut=(role, fault))
                    local = s if role == "S" else t
                    self.assertEqual("unknown", local.result.state)
                    self.assertNotIn("final_" + role, local.channel.sent)
                    self.assertEqual(("unknown", "unknown"), tuple(r.state for r in local.recovered))
                    self.assertIsNotNone(local.active)

    def test_final_handoff_orders_against_the_winning_stop(self):
        from tests.cross_pair_fixtures import run_pair

        for case, emitted in (("stop_first", False), ("final_first", True)):
            with self.subTest(case=case):
                s, _ = run_pair(case)
                self.assertEqual(emitted, "final_S" in s.channel.sent)
                self.assertEqual(("final", "stop") if emitted else ("stop",), tuple(s.order))

    def test_final_handoff_requires_the_exact_published_transcript(self):
        from tests.cross_pair_fixtures import run_pair

        s, t = run_pair("changed_transcript")
        self.assertIsNotNone(s.restart_record)
        self.assertNotIn("final_S", s.channel.sent)
        self.assertEqual("absent", t.result.state)

    def test_unconfirmed_remedy_runs_through_the_real_parser_with_the_effective_root(self):
        """P17: the printed remedy names the effective root and parses as the exact unpair request."""
        import shlex
        from floati.cli import _parser
        from floati.cross_pair import outcome

        pair_id = "6e5adfd61c91fc7e638d59c5355fde1e"
        for root in ("/absolute/fleet", "\x2fUsers/me/it's a fleet"):
            with self.subTest(root=root):
                remedy = outcome("unconfirmed", pair_id, root=root).remedy
                argv = shlex.split(remedy)
                self.assertEqual("floati", argv[0])
                args = _parser().parse_args(argv[1:])
                self.assertEqual(("cross", "unpair", root, pair_id, None),
                                 (args.command, args.cross_verb, args.root, args.pair_id, args.idempotency_key))
        self.assertEqual("floati cross unpair --root /absolute/fleet --pair-id " + pair_id,
                         outcome("unconfirmed", pair_id, root="/absolute/fleet").remedy)
        with self.assertRaises(ValueError):
            outcome("unconfirmed", pair_id)

    def test_the_one_way_lines_fit_80_columns_and_never_split_a_label(self):
        from floati.cross_pair import one_way_lines

        for label in ("a", "bravo-box", "a-label.with_all-the.marks-that_wrap.at-hyphens", "L" * 64):
            with self.subTest(label=label):
                lines = one_way_lines(label)
                self.assertTrue(all(len(line) < 80 for line in lines), lines)
                self.assertEqual(
                    f"This machine can send to {label} only while {label} is connected here. "
                    "To send from here at any time, pair once more with the other machine showing the code, and give "
                    "that pair its own label.", " ".join(lines))
                self.assertEqual(2, sum(line.count(label) for line in lines) if len(label) > 1 else 2)

    def test_the_way_is_read_from_the_recorded_transport_and_not_from_who_showed_the_code(self):
        from floati.cross_dial import receives_only

        ssh = {"name": "ssh", "mode": "strict", "user": "builder", "host": "desk.example", "port": 22,
               "launcher": "/opt/bin/floati"}
        for role, transport, expected in (
                ("S", {"name": "direct", "address": "127.0.0.1:47220"}, True),
                ("T", {"name": "direct", "address": "127.0.0.1:47220"}, False),
                ("S", {"name": "ssh", "mode": "relay"}, True), ("T", ssh, False),
                ("S", {"name": "unreadable"}, False)):
            with self.subTest(role=role, transport=transport["name"]):
                self.assertIs(expected, receives_only({
                    "schema_version": 2, "role": role, "transport": transport,
                    "peer_descriptor": {"ssh_launcher": "/opt/bin/floati"}}))

    def test_keeps_code_free_completion_and_remedy_visible(self):
        from tests.cross_pair_fixtures import run_pair

        s, t = run_pair("lost_t")
        self.assertIn(s.result.remedy, s.surface.visible or "")
        self.assertIn(s.result.pair_id, s.surface.visible)
        self.assertIn(t.result.message, t.surface.visible or "")
        self.assertNotIn("Return code", t.surface.visible)
        self.assertNotIn("Compare code", s.surface.visible)

    def test_final_t_wait_uses_the_full_ten_seconds(self):
        from tests.cross_pair_fixtures import run_pair

        s, _ = run_pair("lost_t")
        self.assertEqual(10, s.final_wait)

    def test_the_frozen_clock_keeps_every_ceremony_deadline_exact_at_any_host_reading(self):
        """`final_wait` is `(now + 10) - now`, which float arithmetic keeps exact only at some readings.

        At this pinned reading (lowest bit 2**-33) `now + 10` crosses 2**20, where the ulp is 2**-32, so
        the sum is a tie that rounds half-even to 1048582.0 and the difference is `10 - 2**-33`. A host fails
        `test_final_t_wait_uses_the_full_ten_seconds` at such a reading for a reason that is the fixture's, not the
        product's: the product only adds seconds and compares with `>=` (cross_pair._Exchange).
        """
        from tests.cross_pair_fixtures import frozen_clock

        reading = 2.0 ** 20 - 4 + 2.0 ** -33
        self.assertNotEqual(10, (reading + 10) - reading, "the pinned reading no longer reproduces the rounding")
        now = frozen_clock(reading)
        self.assertLessEqual(now, reading)
        self.assertLess(reading - now, 1)
        for seconds in (10, 30, 120, 600):
            self.assertEqual(seconds, (now + seconds) - now)

    def test_both_local_policies_survive_published_activation_and_restart(self):
        from tests.cross_pair_fixtures import run_pair

        s, t = run_pair("success", policies=(("auditor", "reader"), ("auditor",)))
        for endpoint in (s, t):
            self.assertEqual(["auditor", "reader"], endpoint.restart_record["allowlist"])
            self.assertEqual(["auditor"], endpoint.restart_record["wake_list"])
            self.assertNotEqual(endpoint.restart_record["ceremony_id"], endpoint.restart_record["opening_id"])
            self.assertEqual(endpoint.opened_record["ceremony_token"], endpoint.restart_record["ceremony_token"])
            self.assertEqual(endpoint.opened_record["ceremony_id"], endpoint.restart_record["opening_id"])

    def test_selected_panels_and_authenticated_wire_drive_both_role_outcomes(self):
        from tests.cross_pair_fixtures import run_pair

        for case, states in (
            ("success", ("seen", "reported")),
            ("bad_a", ("absent", "absent")),
            ("bad_b", ("absent", "absent")),
            ("wrong_leaf", ("absent", "absent")),
            ("lost_s", ("unconfirmed", "absent")),
            ("lost_t", ("unconfirmed", "reported")),
            ("duplicate_commit", ("absent", "absent")),
        ):
            with self.subTest(case=case):
                s, t = run_pair(case)
                self.assertEqual(states, (s.result.state, t.result.state))
                self.assertEqual(s.result.state in {"unconfirmed", "seen"}, s.active is not None)
                self.assertEqual(t.result.state == "reported", t.active is not None)
                self.assertEqual(case not in {"wrong_leaf", "bad_a", "duplicate_commit"},
                                 any("Return code" in frame for frame in t.surface.captured))
                self.assertIn(s.result.message, s.surface.visible or "")
                self.assertIn(t.result.message, t.surface.visible or "")
                self.assertLessEqual(s.surface.reads, 1)
                self.assertLessEqual(t.surface.reads, 1)
                if s.result.state == "unconfirmed":
                    from tests.cross_pair_fixtures import FIXTURE_ROOT
                    self.assertEqual(
                        f"floati cross unpair --root '/fixture/it'\"'\"'s a fleet' --pair-id {s.result.pair_id}",
                        s.result.remedy,
                    )
                    self.assertEqual("/fixture/it's a fleet", FIXTURE_ROOT)
                for end in (s, t):
                    self.assertNotIn("\x1b", "\n".join(end.surface.captured))
                    self.assertNotIn("\u202e", "\n".join(end.surface.captured))
                    if end.active is not None:
                        self.assertNotIn("gate_root", repr(end.active))
                        self.assertNotEqual(end.active["opening_id"], end.active["ceremony_id"])

    def test_publication_cuts_select_only_settled_outcomes(self):
        from tests.cross_pair_fixtures import run_pair

        for role, other in (("S", "T"), ("T", "S")):
            for cut, expected in (("stage_sync", "absent"), ("store", "absent"), ("rename", "absent"),
                                  ("gate", "absent"), ("published", "unknown"), ("anchor", "unknown")):
                with self.subTest(role=role, cut=cut):
                    s, t = run_pair("success", cut=(role, cut))
                    local = s if role == "S" else t
                    self.assertEqual(expected, local.result.state)
                    peer = t if other == "T" else s
                    self.assertEqual("absent" if other == "T" else "unconfirmed", peer.result.state)
                    self.assertNotIn(f"final_{role}", local.channel.sent)
                    recovered = ("unconfirmed" if role == "S" else "reported") if expected == "unknown" else "absent"
                    self.assertEqual((recovered, recovered), tuple(item.state for item in local.recovered))


class PairJournalTests(unittest.TestCase):
    def test_charges_survive_restart_and_refuse_before_exposure(self):
        from tests.cross_pair_fixtures import JournalFixture

        with JournalFixture() as fixture:
            for index in range(32):
                opening = fixture.charges.open("S" if index % 2 else "T")
                fixture.charges.close(opening)
            fixture.restart()
            with self.assertRaises(ProtocolRefusal) as caught:
                fixture.charges.open("T")
            self.assertEqual("cross_ceremony_quota", caught.exception.code)
            fixture.day = "2026-01-02"
            opening = fixture.charges.open("S")
            self.assertIsNotNone(opening)
            fixture.charges.close(opening)
            fixture.day = "2026-01-01"
            with self.assertRaises(ProtocolRefusal):
                fixture.charges.open("T")

    def test_orphan_close_does_not_settle_unrelated_pending_publication(self):
        from floati.cross_journal import journal_file
        from tests.cross_journal_harness import snapshot
        from tests.cross_pair_fixtures import JournalFixture

        with JournalFixture() as fixture:
            opening = fixture.charges.open("T")
            view = fixture.journal.read_committed(require_settled=True)
            with (fixture.directory / journal_file(view.generation)).open("ab") as stream:
                stream.write(b"{")
            before = snapshot(fixture.directory)
            with self.assertRaises(ProtocolRefusal) as caught:
                fixture.charges.close(opening, abandoned=True)
            self.assertEqual("cross_publication_pending", caught.exception.code)
            self.assertEqual(before, snapshot(fixture.directory))

    def test_candidate_requires_live_local_scope_and_available_label(self):
        from dataclasses import replace

        from tests.cross_pair_fixtures import JournalFixture

        with JournalFixture() as fixture:
            existing = "b" * 32
            candidate = "c" * 32
            fixture.seed_pair(existing, "desk")
            opening = fixture.charges.open("T")
            fixture.charges.check_candidate(opening, candidate, "new-desk")
            for changed, pair, label, expected in (
                (replace(opening, token="1" * 32), candidate, "new-desk", "cross_ceremony_token_invalid"),
                (replace(opening, enable_generation=8), candidate, "new-desk", "cross_ceremony_token_invalid"),
                (opening, existing, "new-desk", "cross_pairing_collision"),
                (opening, candidate, "desk", "cross_pair_label_in_use"),
            ):
                with self.subTest(expected=expected), self.assertRaises(ProtocolRefusal) as caught:
                    fixture.charges.check_candidate(changed, pair, label)
                self.assertEqual(expected, caught.exception.code)
            fixture.charges.close(opening)
            with self.assertRaises(ProtocolRefusal):
                fixture.charges.check_candidate(opening, candidate, "new-desk")

    def test_unpair_retry_refuses_another_key_or_cause_and_reports_retired_history_unknown(self):
        from tests.cross_pair_fixtures import JournalFixture
        from floati.cross_authority import Capability
        from floati.cross_pair_storage import unpair

        with JournalFixture() as fixture:
            local, disabled = "b" * 32, "c" * 32
            fixture.seed_pair(local, "desk")
            receipt = unpair(fixture.journal, local, "original-key")
            self.assertEqual("revoked", receipt.state)
            self.assertEqual("conflict", unpair(fixture.journal, local, "other-key").state)
            fixture.seed_pair(disabled, "other")
            fixture.journal.append(Capability("L", pair_id=disabled, verb="disable"), dict(
                kind="cross_pair_revoked", schema_version=1, id="cross-pair-revoked-" + disabled,
                pair_id=disabled, cause="disable", idempotency_key=None,
                enable_id=fixture.enable, enable_generation=1,
            ))
            self.assertEqual("conflict", unpair(fixture.journal, disabled, "original-key").state)
            # Give the fold closed opening rows to reclaim while retaining
            # the attended activation and its revocation.
            for _ in range(2):
                fixture.charges.close(fixture.charges.open("T"))
            self.assertEqual("compacted", fixture.journal.compact(Capability("M", verb="compact"))["state"])
            fixture.restart()
            self.assertIn(unpair(fixture.journal, local, "original-key").state, {"revoked", "unknown"})
            self.assertNotEqual("revoked", unpair(fixture.journal, local, "other-key").state)
            opening = fixture.charges.open("T")
            with self.assertRaises(ProtocolRefusal) as caught:
                fixture.charges.check_candidate(opening, local, "reissued")
            self.assertEqual("cross_pairing_collision", caught.exception.code)

    def test_open_refuses_when_the_activation_hold_cannot_fit(self):
        from tests.cross_pair_fixtures import JournalFixture
        from floati.cross_reserve import Budget

        with JournalFixture() as fixture:
            fixture.journal.budget = Budget(64 * 1024, 10000)
            before = fixture.journal.read_committed(require_settled=True)
            with self.assertRaises(ProtocolRefusal):
                fixture.charges.open("S")
            self.assertEqual(before, fixture.journal.read_committed(require_settled=True))

    def test_unpair_is_offline_reserved_and_scoped_after_label_reuse(self):
        from tests.cross_pair_fixtures import JournalFixture
        from floati.cross_pair_storage import unpair

        with JournalFixture() as fixture:
            old, new = "b" * 32, "c" * 32
            fixture.seed_pair(old, "desk")
            fixture.fill_ordinary_control()
            receipt = unpair(fixture.journal, old, "remove-old")
            self.assertEqual(("revoked", old), (receipt.state, receipt.pair_id))
            self.assertEqual("cross-pair-revoked-" + old, receipt.record_id)
            fixture.restart()
            fixture.seed_pair(new, "desk")
            repeat = unpair(fixture.journal, old, "remove-old")
            self.assertEqual(receipt.record_id, repeat.record_id)
            self.assertTrue(fixture.is_active(new))
            self.assertFalse(fixture.is_active(old))


class AdjacentFrozenVectorsTests(unittest.TestCase):
    """Appendix V/V6 encodings owned by the journal and later wire rows."""

    def test_appendix_v_gate_prefixes(self):
        from floati.cross_pair_codes import direction_key, gate_prefix

        root = bytes.fromhex("cdececad71a9e602f6d6b8486c1c91a1c99d47707673d5f7b314a4075b42ce8c")
        pair = bytes.fromhex("6e5adfd61c91fc7e638d59c5355fde1e")
        for direction, key_hex, low, high in (
            ("S-to-T", "d7f171dbba33569d30e9bfe6869372484d2814d065366027977042cd378fbf1a",
             "0300000000000000000000000000000000000000000000000000000000000001d28d46abfc238b95ccce2f76babf88b21d3b51f83bc62f83c8df903cce56edaa",
             "030000000000000000000000000000000000000000000000001fffffffffffff98b15ae7d47888d52689b4f871e1e06826884253fd391e9a71b957e0a7f89bac"),
            ("T-to-S", "bd1919eb673d4f59b44aed22a2e63a3ced376acc5d15ecdb41052d222fe75abf",
             "03000000000000000000000000000000000000000000000000000000000000011e3a3aaf4e0489081c4a5c46230021258d857c15cfb62242d881a8907059167b",
             "030000000000000000000000000000000000000000000000001fffffffffffff1c7d45588ee017efe04773bb27e43eca5d0562d483f1dd5d33c9d5f84464b36d"),
        ):
            with self.subTest(direction=direction):
                key = direction_key(root, pair, direction)
                self.assertEqual(key_hex, key.hex())
                self.assertEqual(low, gate_prefix(key, 1).hex())
                self.assertEqual(high, gate_prefix(key, 2**53 - 1).hex())

    def test_appendix_v_delivery_bodies_hold_and_genesis(self):
        from floati.cross_coordinates import enc, envelope_id, receipt_id
        from floati.cross_delivery import sender_receipt
        from floati.cross_journal import genesis_head
        from floati.framing import encode_frame
        from floati.inbound_hold import envelope_digest

        pair, direction = "6e5adfd61c91fc7e638d59c5355fde1e", "S-to-T"
        env_wire = "{\"direction\":\"S-to-T\",\"doc\":null,\"envelope_id\":\"renv-e61301a8f05990f0368f8fe68381aea4\",\"kind\":\"ask_question\",\"message_class\":\"normal\",\"note\":\"Which test covers the gate counter?\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"recipient_node\":\"builder-a\",\"reply_to\":null,\"repo\":null,\"sender_node\":\"architect-a\",\"sender_timestamp\":\"2026-11-24T12:00:00.000Z\",\"seq\":1,\"sha\":null,\"v\":5}"
        envelope = dict(v=5, direction=direction, doc=None, envelope_id=envelope_id(pair, direction, 1),
                        kind="ask_question", message_class="normal", note="Which test covers the gate counter?",
                        pair_id=pair, recipient_node="builder-a", reply_to=None, repo=None,
                        sender_node="architect-a", sender_timestamp="2026-11-24T12:00:00.000Z", seq=1, sha=None)
        self.assertEqual("renv-e61301a8f05990f0368f8fe68381aea4", envelope["envelope_id"])
        self.assertEqual(env_wire.encode("ascii"), encode_frame(envelope)[:-1])
        env_digest = hashlib.sha256(enc(b"floati-remote-envelope-v5") + enc(encode_frame(envelope)[:-1])).hexdigest()
        self.assertEqual("768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033", env_digest)
        self.assertEqual("rcpt-5d78cc5624e93a960b359071c214d047", receipt_id(pair, direction, 1, env_digest))
        for result, expected_wire, expected_digest in (
            ({"accepted": {"record_id": "rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f"}},
             "{\"direction\":\"S-to-T\",\"envelope_digest\":\"768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033\",\"envelope_id\":\"renv-e61301a8f05990f0368f8fe68381aea4\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"receipt_id\":\"rcpt-5d78cc5624e93a960b359071c214d047\",\"result\":{\"accepted\":{\"record_id\":\"rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f\"}},\"seq\":1,\"v\":5}",
             "93f0813167d27e50dac00e9cf508c546a757271b288980db26568697681be4c0"),
            ({"refused": {"code": "cross_node_not_allowed"}},
             "{\"direction\":\"S-to-T\",\"envelope_digest\":\"768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033\",\"envelope_id\":\"renv-e61301a8f05990f0368f8fe68381aea4\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"receipt_id\":\"rcpt-5d78cc5624e93a960b359071c214d047\",\"result\":{\"refused\":{\"code\":\"cross_node_not_allowed\"}},\"seq\":1,\"v\":5}",
             "f5e305a34655e46bbb86ac2a74311dfdf1543cfb9dba4c9a486166a9ac92b1a9"),
        ):
            with self.subTest(result=result):
                body, digest = sender_receipt(dict(pair_id=pair, direction=direction, delivery_seq=1,
                                                   envelope_digest=env_digest), result)
                self.assertEqual(expected_wire.encode("ascii"), encode_frame(body)[:-1])
                self.assertEqual(expected_digest, digest)
        hold_wire = "{\"direction\":\"S-to-T\",\"envelope_digest\":\"768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033\",\"id\":\"rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f\",\"kind\":\"remote_message\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"recipient\":\"builder-a\",\"sender\":\"peer:desk/architect-a\",\"seq\":1,\"tenant_id\":\"tenant-vector\",\"timestamp\":\"2026-11-24T12:00:01.250Z\",\"v\":5}"
        projection = dict(direction=direction, envelope_digest=env_digest, pair_id=pair, seq=1, v=5,
                          id="rmsg-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f", kind="remote_message",
                          recipient="builder-a", sender="peer:desk/architect-a", tenant_id="tenant-vector",
                          timestamp="2026-11-24T12:00:01.250Z")
        self.assertEqual(hold_wire.encode("ascii") + b"\n", encode_frame(projection))
        self.assertEqual("54be27bc5f66f399ea999b100d5107f4ac0ad1cc02ae25c514761a87aca0d946", envelope_digest(projection))
        self.assertEqual("53dda02bffbe06adba30ce0736f1f384aff1d426eaf50bee47e0f95534d5871e",
                         genesis_head("cross-0190f0e1a2b37c4d8e9f0a1b2c3d4e5f-g1"))

    def test_v6_typed_identifier_preimages_and_ordered_trust(self):
        from floati.cross_coordinates import enc, envelope_id, receipt_id, trust_coordinate

        pair, direction = "6e5adfd61c91fc7e638d59c5355fde1e", "S-to-T"
        env_digest = "768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033"
        fields = enc(bytes.fromhex(pair)) + enc(direction.encode("ascii")) + (1).to_bytes(8, "big")
        for name, preimage, actual_id, invalid_id, expected, expected_hash in (
            ("envelope", enc(b"floati-envelope-id-v5") + fields, envelope_id(pair, direction, 1),
             "renv-2d4929399ad3ca1440119f744d86bf73",
             "00000015666c6f6174692d656e76656c6f70652d69642d7635000000106e5adfd61c91fc7e638d59c5355fde1e00000006532d746f2d540000000000000001",
             "e61301a8f05990f0368f8fe68381aea4a9df6f36629d57d9d49a3daf2393a1a9"),
            ("receipt", enc(b"floati-receipt-id-v5") + fields + enc(bytes.fromhex(env_digest)),
             receipt_id(pair, direction, 1, env_digest), "rcpt-2cc28886b09d841d891902cd041610b9",
             "00000014666c6f6174692d726563656970742d69642d7635000000106e5adfd61c91fc7e638d59c5355fde1e00000006532d746f2d54000000000000000100000020768329c6cb80fc7cb67bf2fe74d722109cfb4d4aae9483106435745d4edf5033",
             "5d78cc5624e93a960b359071c214d047ba4eaeb0f55d6b4aac9534dd6b83d337"),
        ):
            with self.subTest(name=name):
                self.assertEqual(expected, preimage.hex())
                self.assertEqual(expected_hash, hashlib.sha256(preimage).hexdigest())
                self.assertEqual(expected_hash[:32], actual_id.split("-")[1])
                self.assertNotEqual(invalid_id, actual_id)
        bodies = (
            json.loads("{\"cause\":null,\"enable_generation\":7,\"enable_id\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"id\":\"cross-optin-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-enable-started\",\"kind\":\"cross_optin\",\"phase\":\"enable_started\",\"schema_version\":0}"),
            json.loads("{\"cause\":null,\"enable_generation\":7,\"enable_id\":\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\",\"id\":\"cross-optin-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-enable-complete\",\"kind\":\"cross_optin\",\"phase\":\"enable_complete\",\"schema_version\":0}"),
        )
        self.assertEqual("bc6982a106c79869a41ac822754701635c05216de5093a13eabddcdf42c50643",
                         hashlib.sha256(enc(b"floati-trust-genesis-v6") + enc(bytes.fromhex("aa" * 16))
                                        + (7).to_bytes(8, "big")).hexdigest())
        self.assertEqual("245d68f9b91f4e9f9b4e7501640faafaaff819cf0d5128e51f511b1dfa9a4e04", trust_coordinate(bodies[:1])[3])
        self.assertEqual("1aee40f0d1f81f1bb5701938c27866b8005e4586a3294d09e7c6e43bbdef7491", trust_coordinate(bodies)[3])

    def test_v6_prune_and_frame_oracles(self):
        from floati.cross_coordinates import enc, prune_digest
        from floati.framing import encode_frame

        pair, direction = "6e5adfd61c91fc7e638d59c5355fde1e", "S-to-T"
        archive = b"synthetic archive fixture\n"
        self.assertEqual("6325e5c5e2c11cece1ac062f242dffae77c60332290e49aaf883d628e163615f", hashlib.sha256(archive).hexdigest())
        self.assertEqual("46a64cd51fbf1303461da1321ce4f0eb0bfb7f9a92252ec387bd3627aac648ee",
                         prune_digest(pair, direction, 1, archive, []))
        frames = (
            ("{\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"role\":\"S\",\"t\":\"hello\",\"v\":7}",
             "0000004b", "ae1b1561af384aefa48eb3618bc9b98ae288c1082da1a4707cb9d2eafaa50c12"),
            ("{\"code\":\"cross_storage_cap\",\"direction\":\"S-to-T\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"seq\":1,\"t\":\"refusal\"}",
             "00000074", "769316c885bb0e025bb6e123bee01b47c512f4ac5318b9800f32a7c99641d330"),
            ("{\"checkpoint_digest\":null,\"direction\":\"S-to-T\",\"frontier\":0,\"last\":true,\"outstanding\":[],\"page\":0,\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"inventory\",\"receipted\":[[1,\"93f0813167d27e50dac00e9cf508c546a757271b288980db26568697681be4c0\"]],\"scan_id\":\"8b29d06f6858ef93148d5c784feb4fe96c53f545bfeed5656734c5f7167fd0cb\",\"t\":\"reconcile\"}",
             "00000155", "fd67faf53bddc222d3ee982adef59adfbf76748a8ad396d4900505c4e858fef0"),
            ("{\"checkpoint_digest\":\"46a64cd51fbf1303461da1321ce4f0eb0bfb7f9a92252ec387bd3627aac648ee\",\"direction\":\"S-to-T\",\"frontier\":1,\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"checked\",\"scan_id\":\"8b29d06f6858ef93148d5c784feb4fe96c53f545bfeed5656734c5f7167fd0cb\",\"state\":\"pruned\",\"t\":\"reconcile\"}",
             "00000127", "78d3232c059593c2656cd9a0ce04dce823c9e5801c23abbcda3fa06a7e9f9e1a"),
            ("{\"checkpoint_digest\":null,\"direction\":\"S-to-T\",\"frontier\":0,\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"checked\",\"scan_id\":\"8b29d06f6858ef93148d5c784feb4fe96c53f545bfeed5656734c5f7167fd0cb\",\"state\":\"current\",\"t\":\"reconcile\"}",
             "000000ea", "b461d47d0892f6033fed4862f7cd458a1cb479fa11159f16b2685ee263cc490d"),
            ("{\"direction\":\"S-to-T\",\"next_page\":1,\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"continue\",\"scan_id\":\"cb6b8278896c3ad4ef41165b9730b6c2a32b98ebc5d1ceb64773aaadde49e831\",\"t\":\"reconcile\"}",
             "000000c1", "898bee4292346b3d6cd8f85b74c239f48b01ab5d49ab3d1ecaa23a175f03fd2d"),
            ("{\"checkpoint_digest\":null,\"count\":1,\"direction\":\"S-to-T\",\"frontier\":0,\"high\":1,\"outstanding\":[],\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"summary\",\"receipts_digest\":\"5953a06223320a6974db2f46cfe8958522837b942499f1b2ca45a305b0d2291f\",\"scan_id\":\"f62cb89e0bad5b697b461576015e12b90426692f5e38000cdbf445018bd57de9\",\"t\":\"reconcile\"}",
             "00000151", "6edcf872f2fb0df266c10af529f8fb5c512b40d566cfff1246b3d71214b9d859"),
            ("{\"direction\":\"S-to-T\",\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"phase\":\"compare\",\"scan_id\":\"f62cb89e0bad5b697b461576015e12b90426692f5e38000cdbf445018bd57de9\",\"t\":\"reconcile\"}",
             "000000b2", "7c76ab503008e751969f168b5ee730bde83864245c9e328ae445f9961f78fb3f"),
        )
        for wire, size, expected in frames:
            with self.subTest(frame=json.loads(wire)["t"], size=size):
                frame = encode_frame(json.loads(wire))[:-1]
                self.assertEqual(wire.encode("ascii"), frame)
                self.assertEqual(size, enc(frame)[:4].hex())
                self.assertEqual(expected, hashlib.sha256(frame).hexdigest())
        from floati import cross_session

        summary = json.loads(frames[6][0])
        self.assertEqual(summary["receipts_digest"], cross_session._receipts_digest(json.loads(frames[2][0])["receipted"]))
        self.assertEqual(summary["scan_id"], cross_session._summary_id(
            cross_session._pick(summary, cross_session._HEADER), cross_session._pick(summary, cross_session._SUMMARY)))
        inventory = json.loads(frames[2][0])
        header = {name: inventory[name] for name in ("pair_id", "direction", "frontier", "checkpoint_digest")}
        start = hashlib.sha256(enc(b"floati-reconcile-start-v6") + enc(encode_frame(header)[:-1])).digest()
        self.assertEqual("95e3d6add1f42b692b903e26eadabe0ef9e64b40d6116467e874207220c664e4", start.hex())

        def consume(previous, page):
            return hashlib.sha256(enc(b"floati-reconcile-page-v6") + enc(previous) + enc(encode_frame(page)[:-1])).digest()

        page = {name: inventory[name] for name in ("page", "last", "receipted", "outstanding")}
        self.assertEqual(inventory["scan_id"], consume(start, page).hex())
        receipt = page["receipted"][0][1]
        first = consume(start, dict(page, last=False, receipted=[[seq, receipt] for seq in range(1, 257)]))
        self.assertEqual("dde2ad25cf3c572441304d7b5ac2d373f07365e833fe201485e055d8d70bb6d2", first.hex())
        last = consume(first, dict(page, page=1, receipted=[[257, receipt]]))
        self.assertEqual("cb6b8278896c3ad4ef41165b9730b6c2a32b98ebc5d1ceb64773aaadde49e831", last.hex())


class PairActivationTests(unittest.TestCase):
    def test_owned_gate_is_preserved_for_published_or_unsettled_activation(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from floati.cross_gate import GateImage, GateOwner
        from floati.cross_journal import Storage
        from floati.cross_pair_storage import PairEffects, PairGate, require_gate_owner

        journal = "cross-" + "a" * 32 + "-g1"
        old = GateOwner(journal, "a" * 32, 7, "b" * 32, "c" * 32)
        new = GateOwner(journal, "a" * 32, 7, "d" * 32, "e" * 32)
        image = GateImage.empty(journal).provision(old).advance(old, "T-to-S", "in_hwm", 4)
        with TemporaryDirectory() as path:
            storage = Storage(Path(path))
            storage.create("gate-state", image.encoded())
            gate = PairGate(storage)
            gate.provision(new)
            provisional = storage.read("gate-state")

            class Material:
                removed = False

                def discard(self, owner):
                    self.removed = True
                    return "confirmed_absent"

            material = Material()
            effects = PairEffects(gate, material)
            for state in ("pending", "published"):
                self.assertFalse(effects.collect(new, abandoned=True, publication=state))
                self.assertEqual(provisional, storage.read("gate-state"))
                self.assertFalse(material.removed)
            self.assertFalse(effects.collect(new, abandoned=False, publication="absent"))
            for _ in range(2):
                self.assertTrue(effects.collect(new, abandoned=True, publication="absent"))
                self.assertTrue(material.removed)
                after = GateImage.decode(storage.read("gate-state"))
                self.assertEqual((1, 4, 0), require_gate_owner(after, old, "T-to-S"))
                with self.assertRaises(ProtocolRefusal):
                    require_gate_owner(after, new, "T-to-S")

    def test_terminal_field_is_bounded_after_escape(self):
        from floati.cross_pair import panel_field

        value = panel_field("\U0001f680" * 160)
        self.assertLessEqual(len(value), 160)
        self.assertNotIn("\U0001f680", value)


class PairAddressRemedyTests(unittest.TestCase):
    def test_only_the_initial_show_bind_refusal_explains_address(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from floati import cross_pair_adapter as adapter
        from floati.cli import main
        from floati.root import FloatiRoot

        remedy = ("For --address, use this machine's IP address and the port Floati listens on. "
                  "The port must be between 1 and 65535.")
        singular = "cross_endpoint_unproved"
        grant = "cross_transport_grant_unproved"
        with TemporaryDirectory() as folder:
            root = FloatiRoot.open_direct_home(Path(folder).resolve() / "fleet", create=True)
            for role, address, code, later in (
                ("show", "127.0.0.1:65536", singular, False),
                ("show", "bad", grant, False),
                ("join", "127.0.0.1:65536", grant, False),
                ("show", "127.0.0.1:0", singular, True),
                ("show", "127.0.0.1:47210", singular, True),
                ("show", "127.0.0.1:65535", "cross_endpoints_unproven", True),
            ):
                with self.subTest(role=role, address=address):
                    out = StringIO()
                    with patch.object(adapter, "open_pair_services") as services, redirect_stdout(out):
                        services.return_value.require_listening.side_effect = ProtocolRefusal(code, "later", "later advice")
                        rc = main(["cross", "pair", role, "--root", str(root.path), "--address", address])
                    artifact = json.loads(out.getvalue())
                    evidence = artifact["evidence"]
                    self.assertEqual((20, "refused", code), (rc, artifact["status"], evidence["code"]))
                    if later:
                        services.assert_called_once()
                        self.assertEqual(("later", "later advice"), (evidence["detail"], evidence["remedy"]))
                    else:
                        services.assert_not_called()
                        if code == singular:
                            self.assertEqual("the attended bind and local endpoint owner are unproved", evidence["detail"])
                            self.assertEqual(remedy, evidence["remedy"])
                        else:
                            self.assertNotEqual(remedy, evidence["remedy"])

    def test_launcher_advice_is_local_and_only_after_settled_absence(self):
        from unittest.mock import patch
        from floati.cross_pair import outcome
        from tests.cross_pair_fixtures import FixturePairBackend, run_pair

        finish = FixturePairBackend.finish

        def uncertain(backend, opening):
            result = finish(backend, opening)
            return outcome("unknown") if backend.role == "T" else result

        for state, settle in (("absent", finish), ("unknown", uncertain)):
            with self.subTest(state=state), patch.object(FixturePairBackend, "finish", settle):
                show, join = run_pair("launcher")
                self.assertEqual(("absent", state), (show.result.state, join.result.state))
                for end in (show, join):
                    panel = end.surface.captured[-1]
                    for line in ("That machine's Floati is not at the launcher path you typed.",
                                 "Find the launcher path on that machine, then pair again."):
                        self.assertEqual(end is join and state == "absent", line in panel)
                    self.assertNotIn("/opt/", panel)


def _comparison_child(role, scenario):
    """Own the controlling terminal. Replace only the wire exchange and backend."""
    from contextlib import nullcontext
    import os
    from types import SimpleNamespace
    from time import monotonic
    from unittest.mock import Mock
    from floati.cross_pair import Pairing, outcome
    from floati.cross_pair_surface import TerminalSurface

    fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    owned = True

    def current():
        return owned and not (scenario == "revoked" and os.get_terminal_size(fd).columns == 79)

    surface = TerminalSurface(fd, current)
    route = dict(name="direct", address="192.0.2.10:47210")
    if scenario == "ssh":
        route = (dict(name="ssh", mode="relay") if role == "S" else
                 dict(name="ssh", mode="strict", user="builder", host="desk.example", port=22,
                      launcher="/opt/bin/floati"))

    def finish(opening):
        nonlocal owned
        owned = scenario != "lost"
        return outcome("unknown" if scenario.endswith("unknown") else "absent")

    class LocalPairing(Pairing):
        entered = False

        def _compare_and_commit(self, *args):
            if scenario == "generic":
                raise ProtocolRefusal("cross_panel_unavailable", "untrusted detail")
            grants = ("none", "builder-a", "worker")
            if scenario == "large":
                grants += tuple(f"node-{i}" for i in range(20))
            elif scenario.startswith("grant"):
                grants += ("z" * 22,)  # Exactly 80 cells with quotes, separators and the field label.
            surface.draw_transport_comparison(
                role, "000G", "3SGC-18K5" if role == "S" else None, "x" * 90 if scenario == "peer" else "desk",
                route, grants, ("worker",), accepted_address=(
                    dict(host="192.0.2.10", port=47210) if role == "S" and scenario != "ssh" else None))
            value = surface.read_code(monotonic() + 180)
            if value != ("RHFK" if role == "S" else "3SGC18K5"):
                raise AssertionError("incorrect submission")
            self.entered = True

    backend = Mock()
    backend.exclusive.return_value = nullcontext()
    backend.open.return_value = SimpleNamespace(enable_id="aa" * 16)
    backend.finish.side_effect = finish
    pairing = LocalPairing(backend)
    try:
        result = pairing.run(role, surface, lambda *_: Mock(), label="here", address="", label_hint="here",
                             transport=route)
        assert result.state == ("unknown" if scenario.endswith("unknown") else "absent")
    except ProtocolRefusal:
        if scenario not in ("lost", "revoked"):
            raise
    backend.finish.assert_called_once()
    os.close(fd)
    print("SUBMITTED" if pairing.entered else "STOPPED", flush=True)


class ComparisonFitTests(unittest.TestCase):
    def exercise(self, role, width, height, scenario):
        import fcntl
        import os
        import pty
        import select
        import struct
        import sys
        import termios
        from time import monotonic

        pid, master = pty.fork()
        if pid == 0:
            script = "import sys; from tests.test_cross_pair import _comparison_child; _comparison_child(*sys.argv[1:])"
            os.execv(sys.executable, [sys.executable, "-B", "-c", script, role, scenario])

        def resize(columns, rows):
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

        clear = b"\x1b[2J\x1b[H"
        prompt = b"4-character return code from Step 2:" if role == "S" else b"8-character code from the other screen:"
        buffer = bytearray()

        def through(marker):
            end = monotonic() + 8
            while marker not in buffer:
                self.assertFalse(b"STOPPED" in buffer, "comparison refused before expected input")
                if marker == b"STOPPED":
                    self.assertFalse(prompt in buffer, "unexpected comparison input")
                    self.assertFalse(b"SUBMITTED" in buffer, "unexpected comparison submission")
                self.assertTrue(select.select([master], [], [], max(0, end - monotonic()))[0], "missing panel")
                chunk = os.read(master, 8192)
                self.assertTrue(chunk)
                buffer.extend(chunk.replace(b"\r", b""))
            cut = buffer.index(marker) + len(marker)
            data = bytes(buffer[:cut])
            del buffer[:cut]
            return data

        problems = set()

        def frame(suffix, corrected=False):
            import re
            data = through(prompt + b"\n" + suffix + b"\n")
            panel = data.split(clear)[-1]
            rows = panel.decode().split("\n")
            self.assertLessEqual(len(rows), height)
            self.assertTrue(all(len(row) + row.count("–") + row.count("—") < width for row in rows))
            expected = ["Screen tag (for finding this screen only — never type it): 000G"]
            if scenario != "ssh":
                expected.append("This machine accepted the connection at 192.0.2.10:47210." if role == "S"
                                else "Connected to 192.0.2.10:47210.")
            expected.append('On the other machine, this one will be called "desk".')
            if scenario == "ssh":
                expected.append("Connection through SSH. The other machine chooses its SSH settings."
                                if role == "S" else "SSH connection: strict.")
            else:
                expected.append("Connection: direct (no SSH).")
            expected.append("If you finish, the other machine can:")
            grant = '  Send messages here to: "builder-a", "none", "worker"'
            if scenario == "grant-fit":
                grant += ', "' + "z" * 22 + '"'
            expected.append(grant)  # No line about waking: Floati cannot wake anyone for a paired machine yet.
            self.assertFalse(any("Wake these nodes" in row for row in rows), rows)
            if rows[:len(expected)] != expected:
                problems.add("tag, endpoint, peer, mode or complete grants out of order")
            rest = rows[len(expected):]
            if rest[:1] == [""]:
                rest.pop(0)
            steps = (["Step 1. On the other machine, type this 8-character code:   3SGC-18K5",
                      "Step 2. When that screen shows a 4-character code, bring it back here."] if role == "S"
                     else ["On the other machine you chose, find its 8-character code."])
            if rest[:len(steps)] != steps:
                problems.add("comparison steps or displayed value changed")
            rest = rest[len(steps):]
            # What the desk does when the code was wrong there. A small terminal leaves it out for the code's field.
            wrong = "If the other machine says that the code was wrong, press Ctrl-C here and start again."
            for count in (1, 2):
                if role == "S" and " ".join(rest[:count]) == wrong:
                    rest = rest[count:]
                    break
            if rest[:1] == [""]:
                if role == "T":
                    problems.add("unexpected join gap")
                rest.pop(0)
            clock = next(i for i, line in enumerate(rest) if line.startswith("One valid try."))
            warning = rest[:clock]
            if warning[-1:] == [""]:
                warning.pop()
            read = ("Read the return code on the other machine you chose, or ask someone looking at that screen."
                    if role == "S" else "Read the code there or ask someone looking at that screen.")
            if " ".join(warning) != ("These codes are public. What matters is which screen you read. " + read +
                                     " Do not use a code from a message, an agent or a program."):
                problems.add("wrong role warning")
            match = re.fullmatch(r"One valid try\. (\d+) seconds left\.", rest[clock])
            self.assertTrue(match and 1 <= int(match[1]) <= 180)
            if rest[clock+1:clock+3] != ["Your typing stays in this field and clears when you submit or stop.",
                                       "Ctrl-C stops here. This machine has not saved this pair."]:
                problems.add("incomplete typing or stop guidance")
            length = 4 if role == "S" else 8
            correction = (f"Enter the {length}-character code from the other screen. Use digits 0–9 or letters A–Z "
                          "except U. Uppercase and lowercase both work. Spaces and hyphens are ignored. "
                          "O counts as 0, and I or L as 1. That entry did not use your try.")
            if " ".join(rest[clock+3:-3]) != (correction if corrected else ""):
                problems.add("incomplete or mistimed role correction")
            self.assertTrue(rest[-3:] == [prompt.decode(), suffix.decode(), ""])
            return panel

        try:
            resize(width, height)
            through(b"Press Enter")
            os.write(master, b"\n")
            success = scenario in ("direct", "ssh", "grant-fit")
            if success or scenario in ("resize", "idle", "revoked"):
                self.assertTrue(b"180 seconds left." in frame(b""))
                os.write(master, b"\x1b")
                self.assertFalse(b"\x1b" in frame(b"?"))
                os.write(master, b"\n")
                frame(b"", True)
                os.write(master, b"!" * 48)
                frame(b"!" * 48, True)
                os.write(master, b"\x15")
                frame(b"", True)
                value = b"RHFK" if role == "S" else b"3SGC18K5"
                os.write(master, value)
                frame(value, True)
                if scenario == "resize":
                    resize(66, height)
                elif scenario == "idle":
                    resize(width, 15)
                elif scenario == "revoked":
                    resize(79, height)
                if scenario != "idle":
                    os.write(master, b"\n")
            final = through(b"SUBMITTED" if success else b"STOPPED")
            if scenario in ("lost", "revoked"):
                self.assertTrue(final == b"STOPPED" if scenario == "revoked" else clear not in final)
            else:
                self.assertTrue(clear in final)
                settled = final.split(clear)[-1].strip().splitlines()[:-1]
                if success or scenario in ("resize", "idle"):
                    self.assertFalse(value in final.split(clear)[-1])
                    self.assertGreaterEqual(final.count(clear), 2)
                unknown = scenario.endswith("unknown")
                truth = b"Pairing here could not be verified." if unknown else b"Nothing was paired here."
                expected = [truth]
                if scenario in ("large", "grant", "grant-unknown"):
                    expected.insert(0, b"This terminal cannot show both access lists in full.")
                    if not unknown:
                        expected.append(b"Use a supported terminal large enough to show every name, then start again.")
                elif scenario in ("small", "resize", "unknown", "idle", "tiny"):
                    expected.insert(0, b"The pairing instructions do not fit in this terminal.")
                    if not unknown:
                        expected.append(b"Make the terminal larger and start pairing again.")
                self.assertTrue(settled == expected, "incorrect cause, settled fact or next act")
                self.assertFalse(b"untrusted detail" in final)
            if not success and scenario not in ("resize", "idle", "revoked"):
                self.assertFalse(b"Screen tag" in final or prompt in final)
            _, status = os.waitpid(pid, 0)
        except BaseException:
            os.close(master)
            os.waitpid(pid, 0)
            raise
        else:
            os.close(master)
        self.assertEqual(0, status)
        self.assertFalse(problems, sorted(problems))

    def test_complete_comparison(self):
        for width in (140, 80, 100):
            for role in "ST":
                with self.subTest(role=role, width=width):
                    self.exercise(role, width, 24, "direct")

    def test_boundaries_and_correction(self):
        # At 72 columns the full correction needs four lines. With no
        # decorative gaps the complete direct frames need 21 and 20 rows.
        # Step 2 (70 cells) and the typing line (67) independently bind width.
        for role, rows, columns in (("S", 21, 71), ("T", 20, 68)):
            for width, height, scenario in ((72, rows, "direct"), (72, rows - 1, "small"),
                                            (columns, 24, "direct"), (columns - 1, 24, "small"),
                                            (80, 24, "ssh"), (80, 24, "resize"), (80, 24, "idle"),
                                            (80, 24, "revoked"), (80, 4, "tiny"), (81, 24, "grant-fit")):
                with self.subTest(role=role, width=width, height=height, scenario=scenario):
                    self.exercise(role, width, height, scenario)

    def test_settled_local_reason(self):
        for scenario in ("generic", "peer", "large", "grant", "grant-unknown", "unknown", "lost", "small"):
            with self.subTest(scenario=scenario):
                self.exercise("S", 70 if scenario in ("unknown", "lost", "small") else 80, 24, scenario)


class InstalledPairAdapterTests(unittest.TestCase):
    def test_terminal_output_requires_this_process_controlling_route(self):
        import os
        import pty

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)

        def draw():
            from floati.cross_pair_surface import TerminalSurface
            TerminalSurface(slave, lambda: True).draw("pairing panel")

        with self.assertRaisesRegex(ProtocolRefusal, "controlling terminal"):
            draw()

    def test_relay_acquires_only_the_live_unix_window_and_uses_its_absolute_deadline(self):
        import socket
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from time import monotonic

        with TemporaryDirectory() as temp, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            path = Path(temp).resolve() / "pair.sock"
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            expires = monotonic() + 5

            from floati.cross_pair_adapter import PairWindow, open_pair_window

            window = PairWindow.capture(path, expires)

            def verify(candidate, stream):
                return listener.fileno() >= 0 and candidate == window and (
                    stream is None or stream.getpeername() == listener.getsockname())

            def acquire():
                return open_pair_window(lambda: window, verify)

            with acquire() as (stream, deadline), listener.accept()[0] as accepted:
                self.assertEqual(expires, deadline)
                self.assertEqual(socket.AF_UNIX, stream.family)
                stream.sendall(b"window")
                self.assertEqual(b"window", accepted.recv(6))
            path.chmod(0o755)
            with self.assertRaises(ProtocolRefusal) as exposed:
                with acquire():
                    self.fail("the relay opened a nonprivate window")
            self.assertEqual("cross_endpoint_unproved", exposed.exception.code)
            path.unlink()
            with self.assertRaises(ProtocolRefusal) as stale:
                with acquire():
                    self.fail("a stale listening descriptor did not prove a window")
            self.assertEqual("cross_endpoint_unproved", stale.exception.code)

    def test_pairing_open_checks_current_owned_inventory_before_network(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from floati import cross_optin
        from floati.cli import main
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot
        from tests.test_cross_optin import Inventory

        with TemporaryDirectory() as temp:
            path = Path(temp).resolve() / "fleet"
            path.mkdir(mode=0o700)
            store, effects = FixtureStore(), Inventory()
            with patch.object(cross_optin, "open_backend", return_value=(store, effects)),\
                 patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()):
                self.assertEqual(0, main(["cross", "enable", "--root", str(path)]))
            root = FloatiRoot.open_direct_home(str(path))
            journal, _ = cross_optin._journal(root, store, effects, approve=lambda phase, body: False)

            from contextlib import nullcontext
            from floati.cross_pair_storage import AttendedBackend

            class Resources:
                exclusive = staticmethod(nullcontext)

                @staticmethod
                def discard_staged(opening):
                    return "confirmed_absent"

            backend = AttendedBackend(journal, Resources())
            with backend.exclusive():
                opening = backend.open("S")
                self.assertEqual(str(root.path), next(row["plan"]["root"] for row in
                                 journal.read_committed(require_settled=True).records
                                 if row.get("phase") == "enable_started"))
                self.assertEqual("absent", backend.finish(opening).state)
            before = journal.read_committed(require_settled=True)
            del effects.items["gate"]
            with backend.exclusive(), self.assertRaises(ProtocolRefusal):
                backend.open("S")
            self.assertEqual(before, journal.read_committed(require_settled=True))

    def test_installed_show_and_join_refuse_before_attendance_or_transport(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from floati.cli import main

        with TemporaryDirectory() as temp:
            # The direct-home basename is a tenant identifier.
            root = Path(temp).resolve() / "fleet"
            root.mkdir(mode=0o700)
            for role in ("show", "join"):
                with self.subTest(role=role), redirect_stdout(StringIO()) as stdout, patch(
                    "floati.cross_pair_adapter._terminal", side_effect=AssertionError("terminal acquired")
                ):
                    self.assertEqual(20, main(["cross", "pair", role, "--root", str(root),
                                              "--address", "127.0.0.1:47210"]))
                    self.assertEqual("cross_key_store_unavailable", json.loads(stdout.getvalue())["evidence"]["code"])
                    self.assertEqual([], list(root.iterdir()))

    def test_direct_ceremony_publishes_exact_local_routes_through_attended_writer(self):
        import shutil
        import socket
        import ssl
        import stat
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager, nullcontext, redirect_stdout
        from io import StringIO
        from pathlib import Path
        from queue import Queue
        from tempfile import TemporaryDirectory
        from threading import Lock
        from time import monotonic
        from unittest.mock import patch

        from floati import cross_optin
        from floati.cli import main
        from floati.cross_gate import GateImage
        from floati.cross_journal import CHECKPOINT, CrossJournal, Storage, parse_checkpoint
        from floati.cross_keystore import FixtureStore
        from floati.cross_lan_tls import TlsRuntime
        from floati.cross_pair import Pairing
        from floati.cross_pair_adapter import PairConnection, open_pair_window
        from floati.cross_pair_storage import AttendedBackend, PairEffects, PairFiles, PairGate, StagedLeaf
        from floati.root import FloatiRoot
        from tests.cross_pair_fixtures import FixtureSurface
        from tests.test_cross_lan import _leaf
        from tests.test_cross_optin import Inventory

        runtime = TlsRuntime.current()
        supported = True
        try:
            runtime.require()
        except ProtocolRefusal as exc:
            self.assertEqual("cross_runtime_unsupported", exc.code)
            supported = False

        class Resources:
            def __init__(self, root, leaf):
                self.root, self.leaf = root, leaf
                self.lock = Lock()
                self.item = None
                self.owner = None

            def exclusive(self):
                return self.lock

            def stage(self, opening):
                self.staging = self.root / opening.token
                self.staging.mkdir(mode=0o700)
                cert, key, der = self.leaf
                self.cert, self.key = self.staging / cert.name, self.staging / key.name
                shutil.copyfile(cert, self.cert)
                shutil.copyfile(key, self.key)
                return StagedLeaf(der, self.cert, self.key)

            def sync_staging(self, owner, local_der):
                self_test.assertEqual(self.staging.name, owner.ceremony_token)
                self_test.assertEqual(local_der, ssl.PEM_cert_to_DER_cert(self.cert.read_text()))

            def create_item(self, item):
                self_test.assertIsNone(self.item)
                self.item = item

            def promote(self, owner):
                self.owned = self.staging.rename(self.root / owner.pair_id)
                self.owner = owner

            def read_item(self, owner):
                return self.item if self.item is not None and self.item.binding.owner == owner else None

            def read_files(self, owner):
                if owner != self.owner:
                    return None
                cert = self.owned / self.cert.name
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_cert_chain(str(cert), str(self.owned / self.key.name))
                fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).hexdigest()
                return PairFiles(owner, fingerprint, fingerprint)

            def discard_staged(self, opening):
                shutil.rmtree(self.root / opening.token, ignore_errors=True)
                return "confirmed_absent" if not (self.root / opening.token).exists() else "unproved"

        class GateInventory(Inventory):
            def __init__(self, storage):
                super().__init__()
                self.storage = storage

            def create(self, item, start):
                if item == "gate":
                    journal_id = parse_checkpoint(self.storage.read(CHECKPOINT))["journal_id"]
                    self.storage.create("gate-state", GateImage.empty(journal_id).encoded())
                super().create(item, start)

            def read(self, item, start, proof=None):
                if item == "gate" and "gate" in self.items and self.storage.read("gate-state") is None:
                    return "safe_absent", None
                return super().read(item, start, proof)

        class Surface(FixtureSurface):
            def require_selection(self, role, choice):
                self_test.assertEqual((self.role, self.transport), (role, choice))

            def show_wait(self, bound, deadline):
                address.put(bound)

        class Services:
            tls_runtime = runtime

            @contextmanager
            def pair_listener(self, opening, selected, deadline):
                """An open listening socket, as the running listener lends one (tests/test_cross_port_loan.py)."""
                self.require_opening(opening)
                held, loan = socket.socketpair()
                with held, loan, socket.create_server((selected.host, selected.port)) as listener:
                    listener.setblocking(False)
                    yield listener, loan, listener.getsockname()[:2]

            def window_path(self, opening):
                self.require_opening(opening)
                return self.path

            @contextmanager
            def publish_window(self, opening, window, listener):
                self.require_opening(opening)
                self_test.assertEqual(socket.AF_UNIX, listener.family)
                self_test.assertEqual(0o600, stat.S_IMODE(window.path.stat().st_mode))
                self.window, self.window_opening = window, opening
                yield

            def require_relay(self, opening, stream):
                self.require_opening(opening)
                self_test.assertEqual(socket.AF_UNIX, stream.family)

            def verify_window(self, candidate, stream):
                self.require_opening(self.window_opening)
                return candidate == self.window and (stream is None or stream.family == socket.AF_UNIX)

            def __init__(self, backend):
                self.backend = backend
                self.carriers = set()

            def require_opening(self, opening):
                self.backend.require_live(opening)

            @contextmanager
            def own_pair_carrier(self, opening, stream):
                self.require_opening(opening)
                self.carriers.add(stream)
                try:
                    yield
                finally:
                    self.carriers.remove(stream)

        address = Queue()
        codes = (Queue(), Queue())
        self_test = self
        with TemporaryDirectory() as temp, ThreadPoolExecutor(max_workers=1) as workers:
            directory = Path(temp).resolve()
            (directory / "openssl.cnf").write_text(
                "[req]\ndistinguished_name=dn\n[dn]\n[leaf]\n"
                "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                "extendedKeyUsage=serverAuth,clientAuth\nsubjectKeyIdentifier=hash\n",
                encoding="ascii",
            )
            backends, surfaces = {}, {}
            for index, role in enumerate(("S", "T")):
                path = directory / f"fleet-{role.lower()}"
                path.mkdir()
                root = FloatiRoot.open_direct_home(str(path))
                disk = CrossJournal.for_root(root)
                store, inventory = FixtureStore(), GateInventory(disk.storage)
                with patch.object(cross_optin, "open_backend", return_value=(store, inventory)),\
                     patch.object(cross_optin, "confirm", return_value=True), redirect_stdout(StringIO()):
                    self.assertEqual(0, main(["cross", "enable", "--root", str(path)]))
                resources = Resources(path, _leaf(directory, role))
                journal, _ = cross_optin._journal(root, store, inventory, approve=lambda phase, body: False)
                effects = PairEffects(PairGate(journal.storage), resources)

                def prove(record, *, phase, effects=effects, storage=journal.storage):
                    journal_id = parse_checkpoint(storage.read(CHECKPOINT))["journal_id"]
                    return bool(effects.require_record(journal_id, record))

                journal._prove_pair_material = prove
                backends[role] = AttendedBackend(journal, resources)
                surfaces[role] = Surface(codes[index], codes[1-index], "direct", role)

            def operate(role, selection):
                backend, surface = backends[role], surfaces[role]
                services = Services(backend)
                backend.verify_terminal = lambda: surface.require_selection(role, selection)
                expires = monotonic() + 8
                connection = PairConnection(backend, surface, services, role, selection, expires)
                result = Pairing(backend).run(role, surface, connection.connect, label="peer", address="",
                                              label_hint="local", transport=selection, expires=expires)
                self.assertEqual(set(), services.carriers)
                return result

            show = {"name": "direct", "address": "127.0.0.1:00000"}
            if not supported:
                with patch("floati.cross_pair_adapter.socket.socket", side_effect=AssertionError("socket allocated")):
                    self.assertEqual("absent", operate("S", show).state)
                return
            showing = workers.submit(operate, "S", show)
            host, port = address.get(timeout=8)
            join = {"name": "direct", "address": f"{host}:{port:05d}"}
            joined = operate("T", join)
            shown = showing.result(timeout=8)
            self.assertEqual(("seen", "reported"), (shown.state, joined.state))
            self.assertEqual(shown.pair_id, joined.pair_id)
            self.assertEqual({"host": host, "port": port}, surfaces["S"].accepted_address)
            for role, selection in (("S", show), ("T", join)):
                record = backends[role].journal.lookup_pair(shown.pair_id)["activation"]
                self.assertEqual(2, record["schema_version"])
                self.assertEqual(selection, record["transport"])
            # Only the machine without a route of its own is told so, right below the pair line.
            self.assertTrue(surfaces["S"].visible == (
                'Paired here with "peer".\nThe other machine answered after this machine saved the pairing.\n'
                'Check its screen for "Paired here" and this pair ID.\n'
                f"Pair ID: {shown.pair_id}\n"
                "This machine can send to peer only while peer is connected here.\n"
                "To send from here at any time, pair once more with the other machine showing\n"
                "the code, and give that pair its own label."))
            self.assertTrue(surfaces["T"].visible == (
                'Paired here with "peer".\nThe other machine said it saved the pairing first.\n'
                'Check its screen for "Paired here" and this pair ID.\n'
                f"Pair ID: {joined.pair_id}"))

            # Drive the adapter's second, Unix-only showing route as well.
            # The relay drops the connection after its first protocol byte,
            # before it can supply a comparison or activate anything.
            backend, surface = backends["S"], surfaces["S"]
            services = Services(backend)
            private = directory / "relay"
            private.mkdir(mode=0o700)
            services.path = private / "window.sock"
            relay_choice = {"name": "ssh", "mode": "relay"}
            expires = monotonic() + 8
            connection = PairConnection(backend, surface, services, "S", relay_choice, expires)
            showing = workers.submit(Pairing(backend).run, "S", surface, connection.connect,
                                     label="relay-peer", address="", label_hint="local",
                                     transport=relay_choice, expires=expires)
            self.assertIsNone(address.get(timeout=8))
            with open_pair_window(lambda: services.window, services.verify_window) as (stream, deadline):
                self.assertEqual(expires, deadline)
                self.assertEqual(b"\0", stream.recv(1))
            self.assertEqual("absent", showing.result(timeout=8).state)
            self.assertEqual("Nothing was paired here.", surface.visible, "a failed pairing spoke of a route")
            self.assertFalse(services.path.exists())
            self.assertEqual(set(), services.carriers)

    def test_current_terminal_shows_accepted_endpoint_and_both_complete_grants(self):
        import os
        import pty
        import select
        import sys
        from time import monotonic

        script = """
import fcntl
import os
import struct
import termios
from time import monotonic
from floati.cross_pair_surface import TerminalSurface

fd = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 140, 0, 0))
surface = TerminalSurface(fd, lambda: True)
choice = dict(name="direct", address="127.0.0.1:00000")
deadline = monotonic() + 6
assert surface.confirm_transport("S", choice, deadline)
surface.draw_transport_comparison(
    "S", "000G", "3SGC-18K5", "other", choice, ("none", "builder-a"), (),
    accepted_address={"host": "127.0.0.1", "port": 41327},
)
assert surface.read_code(deadline) == "RHFK"
surface.draw("entry accepted")
"""
        pid, master = pty.fork()
        if pid == 0:
            os.execv(sys.executable, [sys.executable, "-B", "-c", script])

        def read_through(marker):
            deadline = monotonic() + 8
            visible = bytearray()
            while marker not in visible:
                delay = deadline - monotonic()
                if delay <= 0 or not select.select([master], [], [], delay)[0]:
                    self.fail("the attended terminal did not show the expected step")
                try:
                    data = os.read(master, 8192)
                except OSError as exc:
                    raise AssertionError("terminal closed before the expected step") from exc
                self.assertTrue(data)
                visible.extend(data)
            return visible

        try:
            read_through(b"Press Enter")
            os.write(master, b"\n")
            compare = read_through(b"4-character return code from Step 2:")
            self.assertTrue(b"This machine accepted the connection at 127.0.0.1:41327." in compare)
            self.assertTrue(b'Send messages here to: "builder-a", "none"' in compare)
            self.assertFalse(b"Wake these nodes" in compare)
            self.assertFalse(b"127.0.0.1:00000" in compare)
            os.write(master, b"!\n")
            read_through(b"That entry did not use your try.")
            os.write(master, b"RHFK\n")
            read_through(b"entry accepted")
            # Keep the controlling PTY alive until the child exits, even
            # after its last output. Closing it first can deliver SIGHUP.
            _, status = os.waitpid(pid, 0)
        except BaseException:
            os.close(master)
            os.waitpid(pid, 0)
            raise
        else:
            os.close(master)
        self.assertEqual(0, status)
