"""NET-CROSS-1b: the installed pair services behind `open_backend` (car floati-20-pairing).

The fixture store stands past `open_backend`, whose real admission stays closed. Leaves come
from the real platform `openssl`, and the direct ceremony runs real TLS over loopback where the
runtime supports TLS 1.3.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
from queue import Queue
import socket
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT


class PairServicesTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        self.backends = {}

    def enabled(self, name):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        path = self.directory / name
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        install = self.directory / f"install-{name}"
        (install / ".floati-install").mkdir(mode=0o700, parents=True)
        store = FixtureStore()

        def installed(*_):
            effects = cross_optin.InstalledInventory(root, store, install)
            effects.unit_directories = (self.directory / f"units-{name}",)
            return store, effects

        self.backends[str(root.tenant_home)] = installed
        with self.backend(), patch.object(cross_optin, "confirm", return_value=True),\
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(0, main(["cross", "enable", "--root", str(path)]))
        return root, store

    def backend(self):
        from floati import cross_optin

        return patch.object(cross_optin, "open_backend",
                            side_effect=lambda root, kind: self.backends[str(root.tenant_home)]())

    def services(self, root):
        from floati.cross_pair_adapter import open_pair_services

        with self.backend():
            return open_pair_services(root)

    def test_the_installed_services_refuse_closed_before_qualification(self):
        from floati.cross_pair_adapter import open_pair_services
        from floati.root import FloatiRoot

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        with self.assertRaises(ProtocolRefusal) as refused:
            open_pair_services(FloatiRoot.open_direct_home(path))
        self.assertEqual("cross_key_store_unavailable", refused.exception.code)
        self.assertEqual([], list(path.iterdir()))

    def test_the_services_bind_the_installed_material_and_journal_of_this_root(self):
        from floati.cross_pair_material import InstalledPairMaterial
        from floati.cross_pair_storage import AttendedBackend

        root, _ = self.enabled("fleet")
        other, _ = self.enabled("other")
        services = self.services(root)
        self.assertIsInstance(services.material, InstalledPairMaterial)
        self.assertIs(services.journal, services.material.journal)
        backend = services.pair_backend(root)
        self.assertIsInstance(backend, AttendedBackend)
        self.assertIs(services.material, backend.resources)
        self.assertIs(services.journal, backend.journal)
        with self.assertRaises(ProtocolRefusal):
            services.pair_backend(other)

    def test_window_custody_requires_the_live_opening_and_a_same_user_relay(self):
        from floati.cross_pair_adapter import PairWindow, peer_user
        from floati.cross_pair_storage import JournalOpenings

        root, _ = self.enabled("fleet")
        services = self.services(root)
        backend = services.pair_backend(root)
        with self.assertRaises(ProtocolRefusal):
            services.window_path(JournalOpenings(services.journal).open("S"))
        with backend.exclusive():
            opening = backend.open("S")
            path = services.window_path(opening)
            from floati.cross_channel import channel_directory

            self.assertEqual(channel_directory(root.tenant_home / "cross") / opening.token[:16], path)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                listener.listen(1)
                record = root.tenant_home / "cross" / "pair-window"
                with services.publish_window(opening, PairWindow.capture(path, monotonic() + 20), listener):
                    self.assertTrue(record.exists())
                self.assertFalse(record.exists())
            mine, theirs = socket.socketpair()
            with mine, theirs:
                self.assertEqual(os.geteuid(), peer_user(mine))
                self.assertIsNone(services.require_relay(opening, mine))
                with patch("floati.cross_pair_services.peer_user", return_value=os.geteuid() + 1),\
                        self.assertRaises(ProtocolRefusal):
                    services.require_relay(opening, mine)
            self.assertEqual("absent", backend.finish(opening).state)
        with self.assertRaises(ProtocolRefusal):
            services.require_opening(opening)

    def test_terminal_qualification_needs_a_foreground_tty_and_a_tls13_runtime(self):
        import pty

        root, _ = self.enabled("fleet")
        services = self.services(root)
        reader, writer = os.pipe()
        try:
            self.assertIs(False, services.qualify_terminal(reader, "S", {"name": "ssh", "mode": "relay"}))
        finally:
            os.close(reader)
            os.close(writer)
        master, slave = pty.openpty()
        try:
            # A terminal that is not this process's foreground terminal does not qualify.
            self.assertIs(False, services.qualify_terminal(slave, "S", {"name": "ssh", "mode": "relay"}))
        finally:
            os.close(master)
            os.close(slave)
        with patch.object(type(services.tls_runtime), "require",
                          side_effect=ProtocolRefusal("cross_runtime_unsupported", "unsupported")):
            self.assertIs(False, services._runtime_qualified())

    def test_ssh_stays_unqualified_until_a_qualification_is_bound(self):
        from floati.cross_ssh import SshTarget

        root, _ = self.enabled("fleet")
        services = self.services(root)
        with patch("floati.cross_ssh.SshProcess", side_effect=AssertionError("ssh spawned")):
            with self.assertRaises(ProtocolRefusal) as refused:
                services.open_ssh(SshTarget("me", "192.0.2.10", 22, "/usr/local/bin/floati", None), bootstrap=True)
        self.assertEqual("cross_runtime_unsupported", refused.exception.code)

    def test_the_advertised_launcher_is_the_absolute_launcher_this_process_was_started_as(self):
        from floati.cross_pair_services import this_launcher

        for argv0, expected in (("/usr/local/bin/floati", "/usr/local/bin/floati"),
                                ("/opt/floati/scripts/floati", "/opt/floati/scripts/floati"),
                                ("floati", ""), ("/usr/local/bin/../bin/floati", ""),
                                ("/opt/my floati/floati", ""), ("/opt/floati/", ""), ("-m", "")):
            with self.subTest(argv0=argv0), patch("sys.argv", [argv0]):
                self.assertEqual(expected, this_launcher())

    def test_a_direct_ceremony_through_the_installed_services_publishes_on_both_roots(self):
        from floati.cross_lan_tls import TlsRuntime
        from floati.cross_pair import Pairing
        from floati.cross_pair_adapter import PairConnection
        from tests.cross_pair_fixtures import FixtureSurface

        supported = True
        try:
            TlsRuntime.current().require()
        except ProtocolRefusal as exc:
            self.assertEqual("cross_runtime_unsupported", exc.code)
            supported = False
        address, codes = Queue(), (Queue(), Queue())

        class Surface(FixtureSurface):
            def require_selection(self, role, choice):
                pass

            def show_wait(self, bound, deadline):
                address.put(bound)

        roots, services, surfaces = {}, {}, {}
        for index, role in enumerate(("S", "T")):
            roots[role], _ = self.enabled(f"fleet-{role.lower()}")
            services[role] = self.services(roots[role])
            surfaces[role] = Surface(codes[index], codes[1 - index], "direct", role)

        def operate(role, selection):
            backend = services[role].pair_backend(roots[role])
            backend.root = str(roots[role].path)
            backend.verify_terminal = lambda: None
            expires = monotonic() + 15
            connection = PairConnection(backend, surfaces[role], services[role], role, selection, expires)
            return Pairing(backend).run(role, surfaces[role], connection.connect, label="peer", address="",
                                        label_hint="local", transport=selection, expires=expires,
                                        ssh_launcher=services[role].ssh_launcher)

        show = {"name": "direct", "address": "127.0.0.1:00000"}
        if not supported:
            with patch("floati.cross_pair_adapter.socket.socket", side_effect=AssertionError("socket allocated")):
                self.assertEqual("absent", operate("S", show).state)
            self.assertEqual([], os.listdir(roots["S"].tenant_home / "cross" / "staging"))
            return
        with ThreadPoolExecutor(max_workers=1) as workers:
            showing = workers.submit(operate, "S", show)
            host, port = address.get(timeout=15)
            joined = operate("T", {"name": "direct", "address": f"{host}:{port:05d}"})
            shown = showing.result(timeout=15)
        self.assertEqual(("seen", "reported"), (shown.state, joined.state))
        self.assertEqual(shown.pair_id, joined.pair_id)
        for role in ("S", "T"):
            journal = services[role].journal
            record = journal.lookup_pair(shown.pair_id)["activation"]
            self.assertEqual("published", journal.lookup_pair(shown.pair_id)["state"])
            self.assertIs(True, services[role].material.prove(record, phase="traffic"))
            pairs = roots[role].tenant_home / "cross" / "pairs" / shown.pair_id
            self.assertEqual(["cert.pem", "key.pem", "token"], sorted(os.listdir(pairs)))
            self.assertEqual([], os.listdir(roots[role].tenant_home / "cross" / "staging"))
        # Each side's leaf is exactly the peer leaf the other side recorded.
        s_record = services["S"].journal.lookup_pair(shown.pair_id)["activation"]
        t_record = services["T"].journal.lookup_pair(shown.pair_id)["activation"]
        self.assertEqual(s_record["local_der_sha256"], t_record["peer_sha256"])
        self.assertEqual(t_record["local_der_sha256"], s_record["peer_sha256"])


if __name__ == "__main__":
    unittest.main()
