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
                enable_id=fixture.enable, enable_generation=7,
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
            self.assertIn(caught.exception.code, {"cross_pairing_collision", "cross_pair_history_unknown"})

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
            ("{\"pair_id\":\"6e5adfd61c91fc7e638d59c5355fde1e\",\"role\":\"S\",\"t\":\"hello\",\"v\":6}",
             "0000004b", "219556b9beb2f6c5e4b3da00dd089bb0904bb31e4ed5aff3b84788cbfd563107"),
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
        )
        for wire, size, expected in frames:
            with self.subTest(frame=json.loads(wire)["t"], size=size):
                frame = encode_frame(json.loads(wire))[:-1]
                self.assertEqual(wire.encode("ascii"), frame)
                self.assertEqual(size, enc(frame)[:4].hex())
                self.assertEqual(expected, hashlib.sha256(frame).hexdigest())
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
                    raise AssertionError(visible.decode("utf-8", errors="replace")) from exc
                self.assertTrue(data)
                visible.extend(data)
            return visible

        try:
            read_through(b"Press Enter")
            os.write(master, b"\n")
            compare = read_through(b"4-character return code from Step 2:")
            self.assertIn(b"This machine accepted the connection at 127.0.0.1:41327.", compare)
            self.assertIn(b'Send messages here to: "builder-a", "none"', compare)
            self.assertIn(b"Wake these nodes here: none", compare)
            self.assertNotIn(b"127.0.0.1:00000", compare)
            os.write(master, b"!\n")
            read_through(b"Enter the complete code")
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
