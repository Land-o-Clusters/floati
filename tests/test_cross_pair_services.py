"""NET-CROSS-1b: the installed pair services behind `open_backend` (car floati-20-pairing).

The fixture store stands past `open_backend`, whose real admission stays closed. Leaves come
from the real platform `openssl`, and the direct ceremony runs real TLS over loopback where the
runtime supports TLS 1.3.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, redirect_stderr, redirect_stdout, suppress
from io import StringIO
import json
import os
from pathlib import Path
from queue import Queue
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from floati.cli import main
from floati.cross_authority import Capability
from floati.cross_journal import SHOWINGS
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
                            side_effect=lambda root, *_: self.backends[str(root.tenant_home)]())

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

    def cli(self, *argv):
        out = StringIO()
        from floati import cross_optin

        with self.backend(), patch.object(cross_optin, "confirm", return_value=True),\
                patch.object(cross_optin, "require_tls"), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(["cross", *argv])
        return code, json.loads(out.getvalue())["evidence"]

    def test_pairing_before_turning_on_finished_says_how_to_finish_or_remove_it(self):
        from floati import cross_optin, cross_pair_adapter
        from floati.cross_journal import CrossJournal
        from floati.cross_keystore import FixtureStore
        from floati.root import FloatiRoot

        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        root = FloatiRoot.open_direct_home(path)
        install = self.directory / "install"
        (install / ".floati-install").mkdir(mode=0o700, parents=True)
        store = FixtureStore()

        def installed():
            effects = cross_optin.InstalledInventory(root, store, install)
            effects.unit_directories = (self.directory / "units",)
            return store, effects

        self.backends[str(root.tenant_home)] = installed
        join = ("pair", "join", "--root", str(path), "--address", "127.0.0.1:47211")
        show = ("pair", "show", "--root", str(path), "--address", "127.0.0.1:47211")
        # Never turned on: no `cross` folder, which used to end in a traceback.
        for argv in (join, show):
            code, evidence = self.cli(*argv)
            self.assertEqual((20, "cross_disabled", "Cross-machine is off for this Floati folder.",
                              f"floati cross enable --root {path}"),
                             (code, evidence["code"], evidence["detail"], evidence["remedy"]), argv)
        self.assertEqual([], list(path.iterdir()), "a refused pairing wrote something")
        # Started and cut before it completed.
        with patch.object(CrossJournal, "append", side_effect=OSError("cut")):
            self.assertEqual(35, self.cli("enable", "--root", str(path))[0])
        for argv in (join, show):
            code, evidence = self.cli(*argv)
            self.assertEqual((20, "cross_enable_approval_invalid",
                              "Turning on cross-machine use never finished for this folder.",
                              f"To finish it, run\nfloati cross enable --root {path} --resume\n"
                              f"To remove that attempt, run\nfloati cross disable --root {path}"),
                             (code, evidence["code"], evidence["detail"], evidence["remedy"]), argv)
        self.assertEqual(0, self.cli("enable", "--root", str(path), "--resume")[0], "the printed command failed")
        with patch.object(cross_pair_adapter, "run_attended", side_effect=ProtocolRefusal("reached", "reached")):
            self.assertEqual("reached", self.cli(*join)[1]["code"], "a finished folder is still refused")

    def test_wake_is_not_offered_and_is_refused(self):
        root, _ = self.enabled("fleet")
        path = root.tenant_home
        before = sorted(str(item) for item in path.rglob("*"))
        for verb in ("show", "join"):
            code, evidence = self.cli("pair", verb, "--root", str(path), "--address", "127.0.0.1:47211",
                                      "--wake", "worker")
            self.assertEqual(
                (20, "cross_wake_unavailable",
                 "Floati cannot wake an agent for a message from another machine yet. Leave out --wake."),
                (code, evidence["code"], evidence["detail"]), verb)
            out = StringIO()
            with redirect_stdout(out), redirect_stderr(StringIO()):
                try:
                    main(["cross", "pair", verb, "--help"])
                except SystemExit:
                    pass
            self.assertIn("--allow", out.getvalue())
            self.assertNotIn("wake", out.getvalue().lower(), verb)
        self.assertEqual(before, sorted(str(item) for item in path.rglob("*")), "a refused pairing wrote something")
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            self.assertEqual(0, main(["describe", "--json"]))
        offered = {" ".join(row["path"]): {option for item in row["arguments"] for option in item["option_strings"]}
                   for row in json.loads(out.getvalue())["evidence"]["commands"]}
        for verb in ("cross pair show", "cross pair join"):
            self.assertIn("--allow", offered[verb])
            self.assertNotIn("--wake", offered[verb], verb)

    def test_pairing_without_an_openssl_floati_can_trust_is_refused_and_says_so(self):
        from floati import cross_pair_material

        root, _ = self.enabled("fleet")
        path = root.tenant_home
        before = sorted(str(item) for item in path.rglob("*"))
        for verb in ("show", "join"):
            with patch.object(cross_pair_material, "OPENSSL_CANDIDATES", (str(self.directory / "openssl"),)):
                code, evidence = self.cli("pair", verb, "--root", str(path), "--address", "127.0.0.1:47211")
            self.assertEqual(
                (20, "cross_openssl_unavailable", "Nothing was paired here. Floati needs openssl at /usr/bin/openssl or "
                 "/bin/openssl, and found none that it can trust."), (code, evidence["code"], evidence["detail"]), verb)
        self.assertEqual(before, sorted(str(item) for item in path.rglob("*")), "a refused pairing wrote something")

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

        # scripts/floati hands Python over with runpy, so argv[0] is the package's own __main__.py.
        for argv0 in ("/opt/floati/scripts/../floati/__main__.py", "/usr/local/bin/floati", "floati", "-m"):
            for metadata, expected in (("/opt/floati/.floati-install", "/opt/floati/scripts/floati"),
                                       ("/opt/my floati/.floati-install", ""), ("opt/floati/.floati-install", "")):
                with self.subTest(argv0=argv0, metadata=metadata), patch("sys.argv", [argv0]):
                    self.assertEqual(expected, this_launcher(Path(metadata)))
        root, _ = self.enabled("fleet")
        services = self.services(root)
        self.assertEqual(str(services.metadata.parent / "scripts" / "floati"), services.ssh_launcher)

    def test_a_closed_terminal_and_a_polite_kill_end_a_pairing_like_ctrl_c(self):
        import signal
        from floati.cross_pair_adapter import hangup_stops

        for number in (signal.SIGHUP, signal.SIGTERM):
            with self.subTest(signal=number):
                before = signal.getsignal(number)
                cleaned = []
                with self.assertRaises(KeyboardInterrupt):
                    with hangup_stops():
                        try:
                            signal.raise_signal(number)
                        finally:
                            signal.raise_signal(number)  # A second one cannot cut the cleaning short.
                            cleaned.append(True)
                self.assertEqual([True], cleaned)
                self.assertIs(before, signal.getsignal(number))

    def test_a_direct_show_without_its_running_listener_refuses_before_anything_starts(self):
        from floati.cross_dial import DirectBind

        root, _ = self.enabled("fleet")
        services = self.services(root)
        before = services.journal.read_committed(require_settled=True).through_seq
        with self.assertRaises(ProtocolRefusal) as refused:
            services.require_listening(DirectBind("192.0.2.10", 47210))
        self.assertEqual("cross_lan_bind_unapproved", refused.exception.code)
        self.assertIn("cross enable", refused.exception.remedy)
        start = {"plan": {"listen": ["192.0.2.10:47210"]}}
        with patch("floati.cross_optin._latest_start", return_value=start):
            with self.assertRaises(ProtocolRefusal) as refused:
                services.require_listening(DirectBind("192.0.2.10", 47210))
            self.assertEqual(("cross_listener_unavailable", "Floati is not listening on 192.0.2.10:47210 now."),
                             (refused.exception.code, refused.exception.detail))
            with patch("floati.cross_channel.listener_running", return_value=True):
                services.require_listening(DirectBind("192.0.2.10", 47210))
        self.assertEqual(before, services.journal.read_committed(require_settled=True).through_seq)

    def holder(self, root, seconds):
        """Another real process that takes this folder's journal lock and keeps it for `seconds`."""
        program = ("import fcntl, sys, time\nhandle = open(sys.argv[1], 'a+b')\nfcntl.flock(handle, fcntl.LOCK_EX)\n"
                   "print('held', flush=True)\ntime.sleep(float(sys.argv[2]))")
        other = subprocess.Popen([sys.executable, "-c", program, str(root.tenant_home / "cross" / "journal.lock"),
                                  str(seconds)], stdout=subprocess.PIPE, text=True)

        def end():
            other.kill()
            other.wait(timeout=20)
            other.stdout.close()

        self.addCleanup(end)
        self.assertEqual("held\n", other.stdout.readline())

    def test_a_busy_folder_neither_ends_a_pairing_at_once_nor_ends_one_without_saying_so(self):
        from floati.cross_pair_adapter import _pair_result

        limit = 8  # TRAFFIC_LOCK_WAIT: what a send or a stop waits.
        nothing = ("Nothing was paired here. Floati was busy with other work in this folder. Run the same command again.")
        base = self.directory
        for side in ("S", "T"):
            for moment in ("before the codes", "after the codes"):
                for seconds in (0.5, 1.4, 3, limit + 1.5):
                    with self.subTest(side=side, moment=moment, seconds=seconds):
                        self.directory = base / f"{side}{moment[0]}{int(seconds * 10)}"
                        self.directory.mkdir(mode=0o700)
                        done = self.ceremony(busy=(side, moment, seconds))
                        if done is None:
                            return
                        outcomes, screens = done
                        mine = outcomes[side]
                        if seconds < limit:
                            self.assertEqual(("seen", "reported"), (outcomes["S"].state, outcomes["T"].state), screens)
                            continue
                        status, evidence, code = _pair_result(mine)
                        self.assertEqual(("absent", "ledger_lock_timeout", 35),
                                         (mine.state, evidence["cause"], code), screens)
                        said = screens[side]
                        if side == "T" and moment == "after the codes":
                            # The other machine said it saved, so checking it stays the next step.
                            self.assertTrue(said.startswith("Floati was busy with other work in this folder.\n"), said)
                            self.assertIn("use its unpair command there", said)
                        else:
                            self.assertEqual(nothing, said)

    def test_a_folder_busy_past_every_wait_says_so_beside_the_unknown_result(self):
        from floati.cross_pair_adapter import _pair_result

        done = self.ceremony(busy=("S", "after the codes", 19))
        if done is None:
            return
        outcomes, screens = done
        status, evidence, code = _pair_result(outcomes["S"])
        self.assertEqual(("unknown", "ledger_lock_timeout", 35), (outcomes["S"].state, evidence["cause"], code))
        said = screens["S"].split("\n")
        self.assertEqual(["Floati cannot tell whether this machine saved the pairing.",
                          "Floati was busy with other work in this folder.", "Check what was saved here:"], said[:3])

    def ceremony(self, roots=None, label="peer", busy=None, early_close=False):
        """One real pairing over loopback TLS, on new folders or on these. Returns (roots, services, pair ID), or None without TLS 1.3.

        `busy` is (side, moment, seconds): another process holds that side's journal from that moment. The ceremony then
        returns both outcomes and both result screens, whatever they are."""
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

        test = self

        class Surface(FixtureSurface):
            def require_selection(self, role, choice):
                pass

            def show_wait(self, bound, deadline):
                address.put(bound)

            def confirm_transport(self, role, selection, deadline):
                if busy is not None and busy[:2] == (self.role, "before the codes"):
                    test.holder(roots[self.role], busy[2])
                return super().confirm_transport(role, selection, deadline)

            def read_code(self, deadline):
                value = super().read_code(deadline)
                if busy is not None and busy[:2] == (self.role, "after the codes"):
                    test.holder(roots[self.role], busy[2])
                return value

        given, roots, services, surfaces = roots, dict(roots or {}), {}, {}
        for index, role in enumerate(("S", "T")):
            if given is None:
                roots[role], _ = self.enabled(f"fleet-{role.lower()}")
            services[role] = self.services(roots[role])
            surfaces[role] = Surface(codes[index], codes[1 - index], "direct", role)

        @contextmanager
        def lent(opening, selected, deadline):
            # An open listening socket, as the running listener lends one (tests/test_cross_port_loan.py).
            held, loan = socket.socketpair()
            with held, loan, socket.create_server((selected.host, selected.port)) as listener:
                listener.setblocking(False)
                yield listener, loan, listener.getsockname()[:2]

        services["S"].pair_listener = lent

        def operate(role, selection):
            backend = services[role].pair_backend(roots[role])
            backend.root = str(roots[role].path)
            backend.verify_terminal = lambda: None
            expires = monotonic() + (15 if busy is None else 45)  # A side left waiting alone ends by then.
            connection = PairConnection(backend, surfaces[role], services[role], role, selection, expires)
            return Pairing(backend).run(role, surfaces[role], connection.connect, label=label, address="",
                                        label_hint="local", transport=selection, expires=expires,
                                        ssh_launcher=services[role].ssh_launcher)

        show = {"name": "direct", "address": "127.0.0.1:00000"}
        if not supported:
            with patch("floati.cross_pair_adapter.socket.socket", side_effect=AssertionError("socket allocated")):
                self.assertEqual("absent", operate("S", show).state)
            self.assertEqual([], os.listdir(roots["S"].tenant_home / "cross" / "staging"))
            return None
        with ThreadPoolExecutor(max_workers=1) as workers:
            showing = workers.submit(operate, "S", show)
            while busy is not None and address.empty() and not showing.done():
                sleep(0.05)
            if busy is not None and address.empty():  # The showing side gave up before it had a connection to wait for.
                return {"S": showing.result()}, {"S": surfaces["S"].captured[-1]}
            host, port = address.get(timeout=15)
            if early_close:
                # Use only the local fixture socket. Wait for the second loan.
                with socket.create_connection((host, port), timeout=3):
                    pass
                host, port = address.get(timeout=3)
            joined = operate("T", {"name": "direct", "address": f"{host}:{port:05d}"})
            shown = showing.result(timeout=15 if busy is None else 90)
        if busy is not None:
            return {"S": shown, "T": joined}, {role: surfaces[role].captured[-1] for role in ("S", "T")}
        self.assertEqual(("seen", "reported"), (shown.state, joined.state))
        self.assertEqual(shown.pair_id, joined.pair_id)
        for role in ("S", "T"):
            journal = services[role].journal
            record = journal.lookup_pair(shown.pair_id)["activation"]
            self.assertEqual("", record["peer_descriptor"]["ssh_launcher"])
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
        return roots, services, shown.pair_id

    def test_a_join_that_cannot_reach_a_pairing_says_why(self):
        from floati.cross_lan_tls import TlsRuntime
        from floati.cross_pair import Pairing
        from floati.cross_pair_adapter import PairConnection, _pair_result
        from tests.cross_pair_fixtures import FixtureSurface

        supported = True
        try:
            TlsRuntime.current().require()
        except ProtocolRefusal as exc:
            self.assertEqual("cross_runtime_unsupported", exc.code)
            supported = False
        root, _ = self.enabled("fleet-t")
        services = self.services(root)
        remedy = ("Check the address, and that both machines are on the same network or VPN. On the other machine, "
                  "floati cross status --root ROOT shows whether it is listening. ROOT is its Floati folder. If it is a "
                  "Mac, check its firewall too. Then start again on both.")

        def join(port, seconds=20):
            selection = {"name": "direct", "address": f"127.0.0.1:{port}"}
            backend = services.pair_backend(root)
            backend.root, backend.verify_terminal = str(root.path), lambda: None
            surface = FixtureSurface(Queue(), Queue(), "direct", "T")
            surface.require_selection = lambda role, choice: None
            expires = monotonic() + seconds
            connection = PairConnection(backend, surface, services, "T", selection, expires)
            outcome = Pairing(backend).run("T", surface, connection.connect, label="far", address="",
                                           label_hint="far", transport=selection, expires=expires,
                                           ssh_launcher=services.ssh_launcher)
            status, evidence, code = _pair_result(outcome)
            return (status, evidence["code"], code), surface.captured[-1]

        def said(port, phrase):
            return (f"Nothing was paired here. Floati could not reach 127.0.0.1:{port}: {phrase}.\n" + remedy)

        def closing(listener):
            stream, _ = listener.accept()
            stream.close()

        def greeting(listener):
            stream, _ = listener.accept()
            with stream, suppress(ConnectionResetError):  # The joining side hangs up with bytes unread.
                stream.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")
                stream.recv(1)

        unreachable = ("degraded", "cross_transport_unreachable", 35)
        if not supported:  # As in `ceremony`: without TLS 1.3 a pairing ends before it dials.
            with patch("floati.cross_pair_adapter.socket.socket", side_effect=AssertionError("socket allocated")):
                self.assertEqual(("degraded", "cross_runtime_unsupported", 35), join(1)[0])
            return
        with socket.create_server(("127.0.0.1", 0)) as unused:
            closed = unused.getsockname()[1]
        self.assertEqual((unreachable, said(closed, "nothing answered at its address")), join(closed), "refused")
        with patch.object(socket.socket, "connect", side_effect=TimeoutError):
            self.assertEqual((unreachable, said(closed, "nothing answered at its address")), join(closed), "no answer")
        with socket.create_server(("127.0.0.1", 0)) as silent:  # The kernel connects. Nothing ever speaks.
            port = silent.getsockname()[1]
            self.assertEqual((unreachable, said(port, "nothing answered at its address")), join(port, 3), "silent")
        for serve, expected, phrase in (
                (closing, ("degraded", "cross_peer_silent_close", 35), "it closed the connection without answering"),
                (greeting, unreachable, "the connection could not be made")):
            with socket.create_server(("127.0.0.1", 0)) as listener, ThreadPoolExecutor(max_workers=1) as workers:
                port = listener.getsockname()[1]
                served = workers.submit(serve, listener)
                self.assertEqual((expected, said(port, phrase)), join(port), serve.__name__)
                served.result(timeout=10)

    def test_a_silent_socket_ends_as_a_timeout_on_every_python(self):
        """Python 3.9 raises socket.timeout, which is a TimeoutError only from 3.10 on."""
        from floati.cross_lan_tls import raw_receive, raw_send

        near, far = socket.socketpair()
        with near, far:
            with self.assertRaises(TimeoutError):
                raw_receive(near, 1, monotonic() + 0.1)
            with self.assertRaises(TimeoutError):
                raw_send(near, b"x" * (1 << 24), monotonic() + 0.1)  # Nobody reads the other end.

    def test_a_pairing_window_that_nobody_opens_ends_as_a_join_that_did_not_come(self):
        from floati.cross_pair import JoinTimeout
        from floati.cross_pair_adapter import PairConnection

        path = self.directory / "w"
        services = SimpleNamespace(window_path=lambda opening: path, own_pair_carrier=lambda *_: nullcontext(),
                                   publish_window=lambda *_: nullcontext())
        waiting = PairConnection(None, SimpleNamespace(show_wait=lambda *_: None), services, "S", {}, monotonic() + 30)
        with self.assertRaises(JoinTimeout):
            waiting._accept_window(object(), monotonic() + 0.2)
        self.assertFalse(path.exists())

    def test_direct_show_limits_first_contribution_to_five_seconds(self):
        from floati.cross_pair import _Exchange
        seen = []
        receive = _Exchange.receive

        def observe(exchange, kind, *keys, **options):
            if kind == "contribute":
                seen.append(exchange.deadline(options.get("seconds", 30)) - exchange.clock())
            return receive(exchange, kind, *keys, **options)

        with patch.object(_Exchange, "receive", observe):
            made = self.ceremony()
        if made is None:  # Without TLS 1.3 there is no pairing to limit.
            self.assertEqual([], seen)
            return
        self.assertEqual(1, len(seen))
        self.assertLessEqual(seen[0], 5)

    def test_a_direct_show_waits_again_after_an_empty_connection(self):
        self.ceremony(early_close=True)

    def test_a_direct_ceremony_through_the_installed_services_publishes_on_both_roots(self):
        self.ceremony()

    def cross(self, root, *arguments):
        """One `floati cross` command on this folder, attended where it asks."""
        from floati import cross_optin

        out = StringIO()
        with self.backend(), patch.object(cross_optin, "confirm", return_value=True),\
                patch.object(cross_optin, "repair_store", return_value={}), redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(["cross", *arguments, "--root", str(root.path)])
        return code, json.loads(out.getvalue())["evidence"]

    def test_unpair_says_how_many_messages_nobody_finished(self):
        self.says_what_was_not_finished("unpair")

    def test_disable_says_how_many_messages_nobody_finished(self):
        self.says_what_was_not_finished("disable")

    def says_what_was_not_finished(self, command):
        from floati import cross_inbox
        from floati.cross_pair_installed import NOT_FINISHED

        if (made := self.ceremony()) is None:
            return
        roots, _, pair = made
        with patch.object(cross_inbox, "unfinished",
                          lambda records: [{"pair_id": pair}, {"pair_id": pair}, {"pair_id": "0" * 32}]):
            code, evidence = self.cross(roots["S"], command, *(("--pair-id", pair) if command == "unpair" else ()))
        self.assertEqual(0, code, evidence)
        said = evidence if command == "unpair" else evidence["pairs_ended"][0]
        self.assertEqual(2, said["not_finished"])
        self.assertTrue(said["copy"].endswith(" " + NOT_FINISHED.format(count=2, label="peer")), said["copy"])

    def compact(self, root, reason="explicit"):
        with patch("floati.cross_journal.admit_compaction", lambda *_, **options: None):
            self.services(root).journal.compact(Capability("L", verb="compact"), reason)

    def test_two_machines_pair_again_after_every_kind_of_new_generation(self):
        """What the owner was told: "then pair again" (R12 Am5.14)."""
        if (made := self.ceremony()) is None:
            return
        roots, services, first = made
        ids = {role: services[role].journal.pair_journal_id() for role in roots}

        def off_and_on(ended):
            code, evidence = self.cross(roots["S"], "disable")
            self.assertEqual((0, "complete"), (code, evidence["state"]))
            command = f"floati cross unpair --root ROOT --pair-id {ended}"
            self.assertEqual([{"label": "peer", "pair_id": ended, "not_finished": 0, "copy": (
                f"On the other machine, run {command} to end the old pair there. ROOT is the Floati folder on that machine.")}],
                evidence["pairs_ended"])
            self.assertEqual(0, self.cross(roots["S"], "enable")[0])
            self.assertEqual(0, self.cross(roots["T"], "unpair", "--pair-id", ended)[0])

        def unpaired(ended):
            for root in roots.values():
                self.assertEqual(0, self.cross(root, "unpair", "--pair-id", ended)[0])

        def compacted(ended):
            unpaired(ended)
            for root, reason in zip(roots.values(), (SHOWINGS, "closeout-replenishment")):
                self.compact(root, reason)

        last, pairs = first, [first]
        for name, step in (("a compaction", compacted), ("disable and enable", off_and_on), ("a compaction again", compacted),
                           ("only an unpair", unpaired)):
            with self.subTest(after=name):
                step(last)
                _, services, last = self.ceremony(roots)
                self.assertNotIn(last, pairs)
                pairs.append(last)
                for role, root in roots.items():
                    journal, gate = services[role].journal, (root.tenant_home / "cross" / "gate-state").read_text()
                    self.assertIn(journal.pair_journal_id(), gate, "the pair was made under another journal ID")
                    with journal.gate_transaction() as held:
                        self.assertEqual([last], [pair.owner.pair_id for pair in held.pairs])
                self.assertEqual(ids["T"], services["T"].journal.pair_journal_id(), "T was never turned off")

    def lossy(self, root, kind):
        """A successor that lost its rows of `kind`, as no release writes one: its own admission would refuse it."""
        from floati import cross_journal

        kept = cross_journal.retained
        with patch.object(cross_journal, "retained", lambda records: [row for row in kept(records) if row["kind"] != kind]):
            self.compact(root)

    def test_an_incomplete_history_refuses_at_once_and_leaves_nothing(self):
        for lost, before in (("cross_pair_revoked", True), ("cross_pair_active", False)):
            with self.subTest(lost=lost):
                self.backends = {}
                name = f"fleet-{lost}"
                root, _ = self.enabled(name)
                pair = self.published(root)
                if before:
                    self.assertEqual(0, self.cross(root, "unpair", "--pair-id", pair)[0])
                self.lossy(root, lost)
                backend = self.services(root).pair_backend(root)
                with backend.exclusive(), self.assertRaises(ProtocolRefusal) as refused:
                    backend.open("S")
                self.assertEqual(("cross_pair_history_unknown", "This folder's pairing history is incomplete. Floati cannot "
                                  "verify that a new pairing is new. Nothing was paired here.", "Use a new Floati folder for "
                                  "cross-machine, and pair that one."),
                                 (refused.exception.code, refused.exception.detail, refused.exception.remedy))
                self.assertEqual([], os.listdir(root.tenant_home / "cross" / "staging"))

    def published(self, root, label="peer"):
        """One pair on this folder alone, with its real key files, item and gate entry."""
        from secrets import token_hex
        from floati.cross_gate import GateOwner
        from floati.cross_pair_storage import PairBinding, PairEffects, PairGate
        from tests.test_cross_pair_material import activation

        services = self.services(root)
        backend, journal, pair_id = services.pair_backend(root), services.journal, token_hex(16)
        with backend.exclusive():
            opening = backend.open("S")
            leaf = backend.stage(opening)
            record = dict(activation(opening, pair_id, leaf), label=label)
            owner = GateOwner(journal.pair_journal_id(), opening.enable_id, opening.enable_generation, opening.token, pair_id)
            effects = PairEffects(PairGate(journal.storage), services.material)
            result = journal.activate_pair(opening.capability(), record, prepare=lambda candidate: effects.prepare(
                PairBinding.from_record(owner, record), leaf, b"g" * 32))
        self.assertEqual("committed", result.status)
        self.last = opening, record
        return pair_id

    def test_the_history_is_judged_again_under_the_lock_that_publishes(self):
        root, _ = self.enabled("fleet")
        self.published(root)
        services = self.services(root)
        from secrets import token_hex
        from tests.test_cross_pair_material import activation

        backend = services.pair_backend(root)
        with backend.exclusive():
            opening = backend.open("S")
            record = dict(activation(opening, token_hex(16), backend.stage(opening)), label="second")
            self.lossy(root, "cross_pair_active")
            prepared = []
            with self.assertRaises(ProtocolRefusal) as refused:
                services.journal.activate_pair(opening.capability(), record, prepare=prepared.append)
        self.assertEqual(("cross_pair_history_unknown", []), (refused.exception.code, prepared))

    def test_an_old_token_of_a_pairing_that_ended_without_a_pair_opens_nothing(self):
        """A compaction does not keep these random IDs. Nothing on disk or in the key store may accept one (R12 Am5.14)."""
        from secrets import token_hex
        from tests.test_cross_pair_material import activation

        root, store = self.enabled("fleet")
        self.published(root)
        services = self.services(root)
        backend, journal = services.pair_backend(root), services.journal
        with backend.exclusive():
            old = backend.open("S")
            leaf = backend.stage(old)
            self.assertEqual("absent", backend.finish(old).state)
        self.compact(root)
        rows = journal.read_committed(require_settled=True).records
        self.assertFalse(any(old.token in json.dumps(row) for row in rows), "the token was kept, so nothing is tested")
        before = {path: path.read_bytes() for path in (root.tenant_home / "cross").rglob("*") if path.is_file()}
        record = dict(activation(old, token_hex(16), leaf), label="old")
        prepared = []
        for act in (lambda: journal.activate_pair(old.capability(), record, prepare=prepared.append),
                    lambda: journal.with_pair_activation(old.capability(), record, enqueue=lambda: True),
                    lambda: journal.record_pair_seen(old.capability(), record, verify_testimony=lambda candidate: True),
                    lambda: backend.openings.check_candidate(old, record["pair_id"], "old")):
            self.assertRaises(ProtocolRefusal, act)
        self.assertEqual([], prepared)
        self.assertIs(False, services.material.prove(record, phase="traffic"))
        self.assertIsNone(store.observe(f"pair/{record['pair_id']}").value)
        self.assertEqual("absent", journal.lookup_pair(record["pair_id"])["state"])
        after = {path: path.read_bytes() for path in (root.tenant_home / "cross").rglob("*") if path.is_file()}
        self.assertEqual(before, after)
        self.assertFalse(any(old.token.encode() in data for data in after.values()))


if __name__ == "__main__":
    unittest.main()
