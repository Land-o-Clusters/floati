"""Cross-machine needs TLS 1.3. Enable and pairing say so before they do anything. Stopping never needs it."""
from __future__ import annotations

import importlib.util
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from floati import cross_optin, cross_pair_adapter
from floati.cli import main
from floati.cross_lan_tls import TlsRuntime
from floati.cross_python import remedy
from floati.cross_peer import InstalledPeer
from floati.errors import ProtocolRefusal
from tests.test_cross_off import OFF, OffCase

DETAIL = (f"Cross-machine needs TLS 1.3, and this Python does not have it: {Path(sys.executable).resolve()}. "
          "Apple's built-in Python is one of these.")


def real_check():
    """The product's own check, also where tests/__init__.py stands past it."""
    TlsRuntime.current().require()


class NoTls13Tests(OffCase):
    def without(self):
        """This process as Apple's Python 3.9 with LibreSSL 2.8.3 runs it."""
        for patcher in (patch.object(ssl, "HAS_TLSv1_3", False), patch.object(cross_optin, "require_tls", real_check)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_the_product_check_is_the_one_tested_here(self):
        spec = importlib.util.spec_from_file_location("floati._fresh_cross_optin", cross_optin.__file__)
        fresh = importlib.util.module_from_spec(spec)
        fresh.__package__ = "floati"
        with patch("floati.copy.register", side_effect=lambda key, text, *_: text):
            spec.loader.exec_module(fresh)
        with patch.object(ssl, "HAS_TLSv1_3", False), self.assertRaises(ProtocolRefusal) as refused:
            fresh.require_tls()
        self.assertEqual("cross_runtime_unsupported", refused.exception.code)

    def test_enable_refuses_before_it_asks_or_writes(self):
        self.without()
        for generation in (1, 2):
            with self.subTest(generation=generation):
                fleet = self.fleet()
                if generation == 2:
                    with patch.object(cross_optin, "require_tls"):
                        self.on(fleet)
                    self.off(fleet)
                asked, before = len(fleet.approvals), fleet.image()
                home = sorted(path.name for path in fleet.root.tenant_home.iterdir())
                with patch.object(cross_optin, "open_backend", side_effect=AssertionError("opened the key store")),\
                        patch.object(cross_optin, "confirm", side_effect=AssertionError("asked")):
                    code, evidence = fleet.case.run_cli(fleet.root, "enable")
                self.assertEqual((20, "cross_runtime_unsupported"), (code, evidence["code"]), evidence)
                self.assertEqual((DETAIL, remedy()), (evidence["detail"], evidence["remedy"]))
                self.assertEqual(asked, len(fleet.approvals))
                self.assertEqual(before, fleet.image())
                self.assertEqual(home, sorted(path.name for path in fleet.root.tenant_home.iterdir()))
                self.assertEqual(0, fleet.turn("enable", "--preview")[0])

    def test_resume_refuses_and_the_attempt_can_still_be_removed(self):
        fleet = self.fleet()
        with patch.object(cross_optin, "require_tls"):
            self.cut(fleet)
        self.without()
        before = fleet.image()
        code, evidence = fleet.turn("enable", "--resume")
        self.assertEqual((20, "cross_runtime_unsupported"), (code, evidence["code"]))
        self.assertEqual(before, fleet.image())
        self.off(fleet, discarded=True)

    def test_disable_status_and_repair_need_no_tls(self):
        fleet = self.fleet()
        with patch.object(cross_optin, "require_tls"):
            self.on(fleet)
        self.pair(fleet)
        self.without()
        self.assertEqual((0, "published"), (lambda code, said: (code, said["journal"]))(*fleet.turn("status")))
        with patch.object(cross_optin, "repair_store", return_value={}):
            self.assertEqual((0, "repaired"), (lambda code, said: (code, said["state"]))(*fleet.turn("status", "--repair")))
        self.off(fleet)
        code, evidence = fleet.turn("status")
        self.assertEqual((0, OFF), (code, evidence["copy"]))

    def test_pairing_says_the_same_words_before_it_opens_anything(self):
        fleet = self.fleet()
        with patch.object(cross_optin, "require_tls"):
            self.on(fleet)
        self.without()
        home = str(fleet.root.tenant_home)
        for argv in (["show", "--ssh-relay"], ["join", "--address", "192.0.2.10:47220"]):
            with self.subTest(argv[0]), patch.object(cross_pair_adapter, "open_pair_services",
                                                    side_effect=AssertionError("opened the key store")):
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = main(["cross", "pair", *argv, "--root", home])
                evidence = json.loads(out.getvalue())["evidence"]
                self.assertEqual((20, "cross_runtime_unsupported", DETAIL, remedy()),
                                 (code, evidence["code"], evidence["detail"], evidence["remedy"]))

    def test_a_send_shows_the_same_words_and_the_command(self):
        from floati.cross_address import render

        self.without()
        peer = object.__new__(InstalledPeer)
        peer.transport = Mock()
        peer.transport.dial.side_effect = lambda *_: TlsRuntime.current().require()
        peer.receipt = lambda record: SimpleNamespace(outcome="UNKNOWN", code="cross_peer_receipt_unknown")
        status = peer._carry(None, "record", "local", deadline=0)
        self.assertEqual(("cross_runtime_unsupported", f"{DETAIL}\n{remedy()}"), (status.code, status.detail))
        fleet = self.fleet()
        _, _, shown = render(status, label="desk", node="x", pair="a" * 32, root=fleet.root, verb="send",
                              detail=status.detail, no_route=False)
        self.assertEqual(status.detail, shown)

    def test_another_runtime_is_not_blamed_on_this_python(self):
        with patch.object(ssl, "HAS_TLSv1_3", True), self.assertRaises(ProtocolRefusal) as refused:
            TlsRuntime("/elsewhere/python", ssl.OPENSSL_VERSION, True).require()
        self.assertEqual("cross_runtime_unsupported", refused.exception.code)
        self.assertNotIn("TLS 1.3", refused.exception.detail)

    def test_the_command_is_whole_and_names_no_variable(self):
        lines = remedy().split("\n")
        self.assertIn("uv python install 3.13", lines)
        self.assertIn('floati cross python "$(uv python find --managed-python 3.13)"', lines)
        self.assertNotIn("FLOATI_PYTHON", remedy())
