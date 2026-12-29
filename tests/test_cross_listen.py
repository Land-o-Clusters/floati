"""NET-LAN-1b-i: the listen plan, its panel, configuration v2, the installed listener and its readback.

The listener tests run below TLS
(a cleartext stand-in for TlsStream and a runtime that needs no TLS 1.3), so every interpreter
runs them; the LAN TLS tests in tests/test_cross_peer.py own the TLS path.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
import socket
from pathlib import Path
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase, mock

from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
from floati.framing import decode_frames, encode_frame
from tests.temp_roots import REAL_TEMP_ROOT
import tests.test_cross_lan as lan
import tests.test_cross_peer as peers


_UNIT = {"darwin": "launchd", "linux": "systemd-user"}.get(sys.platform)
_ADDRESS_REMEDY = "Give an IP address on this machine and a port, for example 192.168.1.20:47210, or any:47210."
_HAND_START = "floati cross listen runs only as the background service that cross enable --listen installs."


def _hand_start_remedy(root):
    return ("Nothing to run here: the service starts by itself when you log in. "
            f"floati cross status --root {root} shows whether it is listening.")


class ListenPlanTests(TestCase):
    def setUp(self):
        from floati.root import FloatiRoot

        temp = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name).resolve()
        path = self.directory / "fleet"
        path.mkdir(mode=0o700)
        path.chmod(0o700)
        self.root = FloatiRoot.open_direct_home(path)
        self.install = self.directory / "install"
        (self.install / ".floati-install").mkdir(mode=0o700, parents=True)
        (self.install / ".floati-install").chmod(0o700)
        self.config = self.install / ".floati-install" / "cross-endpoint.json"

    def write_config(self, row):
        self.config.unlink(missing_ok=True)
        descriptor = os.open(self.config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encode_frame(row))

    def test_the_listen_plan_spells_each_bind_and_requests_this_platforms_unit(self):
        from floati.cross_optin import _plan

        plan = _plan(self.root, ["192.168.1.20:47210", "any:47210", "127.0.0.1:47211", "[::1]:47212",
                                 "192.168.1.20:47210"])
        self.assertEqual(["127.0.0.1:47211", "192.168.1.20:47210", "[::1]:47212", "any:47210"], plan["listen"])
        self.assertEqual(_UNIT, plan["unit"])
        self.assertEqual(([], "none"), (_plan(self.root)["listen"], _plan(self.root)["unit"]))
        for value in ("0.0.0.0:47210", "[::]:47210", "host.example:47210", "192.168.1.20", "192.168.1.20:0",
                      "192.168.1.20:70000", "::1:47210", "-x:1"):
            with self.subTest(value=value):
                with self.assertRaises(ProtocolRefusal) as refused:
                    _plan(self.root, [value])
                self.assertEqual(("cross_lan_address_invalid",
                                  f"{value} is not an address and port Floati can listen on.", _ADDRESS_REMEDY),
                                 (refused.exception.code, refused.exception.detail, refused.exception.remedy))

    def test_the_panel_names_each_bind_its_reach_the_wildcard_and_the_service(self):
        from floati.cross_listen import unit_label
        from floati.cross_optin import _plan, _preview

        plan = _plan(self.root, ["127.0.0.1:47211", "192.168.1.20:47210", "any:47210"])
        label = unit_label(str(self.root.path), plan["unit"])
        self.assertEqual([
            "It listens on 127.0.0.1:47211, reachable from this machine only.",
            "It listens on 192.168.1.20:47210, reachable from the network that address is on.",
            "It listens on any:47210, reachable from every network this machine joins.",
            "Listening on any address includes IPv6, and every network this machine joins later, "
            "not only the one it is on now.",
            f"It installs a background service, {label}, that starts when you log in and keeps listening "
            "until you turn cross-machine off.",
        ], _preview(plan)["panel"])
        self.assertTrue(_preview(plan)["unit_requested"])
        plain = _preview(_plan(self.root))
        self.assertEqual((["It opens no port and starts no background service."], False),
                         (plain["panel"], plain["unit_requested"]))
        self.assertRegex(label, r"\A(com\.landoclusters\.floati\.cross\.[0-9a-f]{32}|floati-cross-[0-9a-f]{32}\.service)\Z")

    def test_configuration_v2_records_the_listen_plan_and_v1_is_unchanged(self):
        from floati.cross_attended import approved_start
        from floati.cross_installed import InstalledInventory, configured_root
        from floati.cross_keystore import FixtureStore
        from floati.cross_optin import _plan

        effects = InstalledInventory(self.root, FixtureStore(), self.install)
        plain = approved_start("a" * 32, 1, "b" * 32, _plan(self.root), schema_version=2)
        listening = approved_start("c" * 32, 1, "d" * 32, _plan(self.root, ["127.0.0.1:47211"]), schema_version=2)
        v1, v2 = effects._config(plain), effects._config(listening)
        self.assertEqual({"enable_id": "a" * 32, "enable_generation": 1, "token": "b" * 32,
                          "root": str(self.root.tenant_home), "schema_version": 1, "unit": "none"},
                         decode_frames(v1)[0])
        row = decode_frames(v2)[0]
        self.assertEqual(dict(enable_id="c" * 32, enable_generation=1, token="d" * 32, root=str(self.root.tenant_home),
                              schema_version=2, unit=_UNIT, listen=["127.0.0.1:47211"]), row)
        for start, payload in ((plain, v1), (listening, v2)):
            with self.subTest(version=decode_frames(payload)[0]["schema_version"]):
                self.config.unlink(missing_ok=True)
                effects.create("configuration", start)
                root, read = configured_root(self.install)
                self.assertEqual((str(self.root.tenant_home), payload), (str(root.tenant_home), read))
        for name, tampered in (("v2 without a unit", dict(row, unit="none")),
                               ("unsorted", dict(row, listen=["127.0.0.1:47211", "127.0.0.1:1"])),
                               ("unspecified", dict(row, listen=["0.0.0.0:1"])),
                               ("v1 with a listener", dict(row, schema_version=1)),
                               ("v2 without a listener", dict(row, listen=[]))):
            with self.subTest(tampered=name):
                self.write_config(tampered)
                with self.assertRaises(ProtocolRefusal) as refused:
                    configured_root(self.install)
                self.assertEqual("cross_enable_inventory_unproved", refused.exception.code)

    def test_a_preview_plans_the_address_and_opens_no_socket(self):
        out, before = StringIO(), sorted(self.root.tenant_home.rglob("*"))
        with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")),\
                redirect_stdout(out), redirect_stderr(StringIO()):
            from floati.cli import main

            code = main(["cross", "enable", "--root", str(self.root.tenant_home), "--preview",
                         "--listen", "127.0.0.1:47212", "--listen", "127.0.0.1:47211"])
        self.assertEqual(0, code, out.getvalue())
        plan = json.loads(out.getvalue())["evidence"]["plan"]
        self.assertEqual((["127.0.0.1:47211", "127.0.0.1:47212"], _UNIT), (plan["listen"], plan["unit"]))
        self.assertEqual(before, sorted(self.root.tenant_home.rglob("*")))

    def listen_config(self, listen=("127.0.0.1:47211",)):
        from floati.cross_installed import _platform_unit

        row = dict(enable_id="c" * 32, enable_generation=1, token="d" * 32, root=str(self.root.tenant_home),
                   schema_version=2 if listen else 1, unit=_platform_unit() if listen else "none")
        if listen:
            row["listen"] = list(listen)
        self.write_config(row)

    def test_cross_listen_reaches_the_store_gate_before_any_socket_or_composition(self):
        from floati import cross_optin
        from floati.cross_listen import run_listen

        self.listen_config()
        unavailable = ProtocolRefusal("cross_key_store_unavailable", "fixture: no key store")
        with mock.patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                mock.patch.object(cross_optin, "open_backend", side_effect=unavailable),\
                mock.patch.object(cross_optin, "_installed_peer", side_effect=AssertionError("composed")),\
                mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
            with self.assertRaises(ProtocolRefusal) as refused:
                run_listen(unit_pid=lambda label, unit: os.getpid())
        self.assertEqual("cross_key_store_unavailable", refused.exception.code)

    def test_cross_listen_outside_its_unit_refuses_with_the_ruled_cause(self):
        from floati import cross_optin
        from floati.cross_keystore import FixtureStore
        from floati.cross_listen import run_listen

        quoted = str(self.root.tenant_home)
        for name, listen, unit_pid in (("the unit manager reports no process", ("127.0.0.1:47211",),
                                        lambda label, unit: None),
                                       ("another process owns the unit", ("127.0.0.1:47211",),
                                        lambda label, unit: os.getpid() + 1),
                                       ("no approved listener", (), lambda label, unit: os.getpid())):
            with self.subTest(case=name):
                self.listen_config(listen)
                options = {} if unit_pid is None else {"unit_pid": unit_pid}
                with mock.patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                        mock.patch.object(cross_optin, "open_backend",
                                          return_value=(FixtureStore(), SimpleNamespace())),\
                        mock.patch.object(cross_optin, "_installed_peer", side_effect=AssertionError("composed")),\
                        mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
                    with self.assertRaises(ProtocolRefusal) as refused:
                        run_listen(**options)
                self.assertEqual(("cross_listener_unavailable", _HAND_START, _hand_start_remedy(quoted)),
                                 (refused.exception.code, refused.exception.detail, refused.exception.remedy))
        # Control: the unit's own process passes the check and reaches the composition.
        self.listen_config()
        reached = AssertionError("reached the composition")
        with mock.patch.object(cross_optin, "_installed_destination", return_value=self.install),\
                mock.patch.object(cross_optin, "open_backend", return_value=(FixtureStore(), SimpleNamespace())),\
                mock.patch.object(cross_optin, "_installed_peer", side_effect=reached):
            with self.assertRaises(AssertionError) as caught:
                run_listen(unit_pid=lambda label, unit: os.getpid())
        self.assertIs(reached, caught.exception)

    def test_a_listener_in_another_process_reads_back_alive_then_inert(self):
        from floati.cross_installed import observe_stdio
        from floati.quiet_window import NativeHost

        with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
            record = dict(schema_version=1, pid=child.pid, start_token=NativeHost().identity(child.pid))
            try:
                self.assertEqual("stdio", observe_stdio(record))
            finally:
                child.stdin.close()
                child.wait(timeout=20)
        self.assertEqual("inert", observe_stdio(record))
        self.assertEqual("pending", observe_stdio(dict(record, schema_version=0)))


class InstalledListenerTests(TestCase):
    """The listener process's serve loop over a fixture root, below TLS."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)

    def setUp(self):
        lan.CrossLanTests.setUp(self)
        patcher = mock.patch("floati.cross_lan.TlsStream", peers._ClearStream)
        patcher.start()
        self.addCleanup(patcher.stop)

    def peer(self, role, index, target=None):
        from floati.cross_lan import GatePair, TlsIdentity
        from floati.cross_peer import InstalledPeer

        cert, key, local = self.leaves[role]
        peer_der = self.leaves["T" if role == "S" else "S"][2]
        pair = GatePair(lan._OWNER, role, lan._ROOT, TlsIdentity(cert, key, local, peer_der), target, 0, 1)
        directory = Path(self.root.name) / f"lan-{role}-{index}"
        owner = lan._Authority(directory, pair)
        # The product's cross directory is private; under a group umask the fixture's would not be.
        directory.chmod(0o700)

        def open_journal(**providers):
            return CrossJournal(directory, storage=owner.storage, anchor_store=owner.journal._anchor_store,
                                enable_inventory=lan._OwnedEnableInventory(),
                                enable_approval=lambda phase, body: False, **providers)

        return owner, InstalledPeer(open_journal, SimpleNamespace(), peers._GateMaterial(owner.pair),
                                    senders=lambda: {"sender"}, runtime=SimpleNamespace(require=lambda: None))

    def registered(self, owner):
        return [row for row in owner.journal.read_committed(require_settled=True).records
                if row["kind"] == "remote_endpoint_registered"]

    def test_channel_is_open_at_each_listening_publication_and_closed_before_retirement(self):
        from floati.cross_channel import channel_path
        from floati.cross_listen import serve

        server, peer = self.peer("S", 0)
        mark, retire = peer.authority.mark_listening, peer.authority.retire
        published, retired = [], []

        def publish(endpoint):
            mark(endpoint)
            record, = [row for row in self.registered(server) if row["id"] == endpoint]
            self.assertEqual("listening", peer.authority.observe(record))
            channel = channel_path(peer.journal.directory)
            self.assertTrue(channel.is_socket(), "listening published without the local request channel")
            published.append(endpoint)

        def close(endpoint):
            channel = channel_path(peer.journal.directory)
            self.assertFalse(os.path.lexists(channel), "channel still present at retirement")
            retire(endpoint)
            retired.append(endpoint)

        stop = threading.Event()
        stop.set()
        with mock.patch.object(peer.authority, "mark_listening", publish),\
                mock.patch.object(peer.authority, "retire", close):
            endpoints = serve(peer, ["127.0.0.1:0"] * 2, stop, Path(self.root.name))
        self.assertEqual(2, len(set(endpoints)))
        self.assertEqual(endpoints, published)
        self.assertEqual(endpoints, retired)
        self.assertEqual(["inert", "inert"], [peer.authority.observe(row) for row in self.registered(server)])

    def check_failed_start(self, specs, error, *, fail_open=False):
        from floati.cross_channel import LocalChannel, channel_path
        from floati.cross_listen import serve

        server, peer = self.peer("S", 0)
        stop = threading.Event()
        stop.set()
        with mock.patch.object(peer.authority, "mark_listening", wraps=peer.authority.mark_listening) as mark,\
                mock.patch.object(LocalChannel, "open", side_effect=error if fail_open else None) as opening:
            with self.assertRaises(error) as caught:
                serve(peer, specs, stop, Path(self.root.name))
        if fail_open:
            opening.assert_called_once_with()
        else:
            self.assertEqual("cross_lan_bind_unapproved", caught.exception.code)
            opening.assert_not_called()
        mark.assert_not_called()
        records = self.registered(server)
        self.assertEqual(len(specs) if fail_open else 1, len(records))
        for record in records:
            self.assertEqual("inert", peer.authority.observe(record))
        self.assertFalse(os.path.lexists(channel_path(peer.journal.directory)))

    def test_second_bind_refusal_retires_the_first_without_publication(self):
        self.check_failed_start(["127.0.0.1:0", "127.0.0.1:9"], ProtocolRefusal)

    def test_channel_open_failure_retires_all_binds_without_publication(self):
        self.check_failed_start(["127.0.0.1:0"] * 2, OSError, fail_open=True)

    def serving(self):
        """A running listener on loopback, its address, and the call that stops it."""
        from floati.cross_listen import serve

        server, peer = self.peer("S", 0)
        stop, pool = threading.Event(), ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown, wait=True)
        self.addCleanup(stop.set)
        running = pool.submit(serve, peer, ["127.0.0.1:0"], stop, Path(self.root.name))
        deadline = monotonic() + 10
        while not (self.registered(server) and peer.authority.observe(self.registered(server)[0]) == "listening"):
            self.assertLess(monotonic(), deadline, "the listener never read back listening")
            stop.wait(0.01)
        record, = self.registered(server)
        return peer, (record["bound"]["host"], record["bound"]["port"]), stop, running

    def silent(self, address):
        stream = socket.create_connection(address, timeout=10)
        self.addCleanup(stream.close)
        return stream

    def closed_after(self, stream, started):
        stream.settimeout(10)
        try:
            self.assertEqual(b"", stream.recv(1))
        except ConnectionResetError:
            pass
        return monotonic() - started

    def test_a_connection_keeps_its_own_deadline_past_the_accept_tick(self):
        # The loop looks at `stop` every second. That tick once cut every handshake short, at a random point.
        _, address, _, _ = self.serving()
        with mock.patch("floati.cross_lan._PREFIX_SECONDS", 1.6):
            started = monotonic()
            held = [self.silent(address) for _ in range(3)]
            for stream in held:
                self.assertGreater(self.closed_after(stream, started), 1.5)

    def test_silent_strangers_hold_only_their_own_places_and_each_place_returns(self):
        peer, address, _, _ = self.serving()
        free = peer.transport._unauthenticated
        with mock.patch("floati.cross_lan._PREFIX_SECONDS", 0.8):
            started = monotonic()
            strangers = [self.silent(address) for _ in range(4)]
            deadline = monotonic() + 5
            while free._value > 12 and monotonic() < deadline:
                sleep(0.01)
            self.assertEqual(12, free._value, "one address has only four places")
            # The fifth is turned away at once instead of waiting behind them.
            self.assertLess(self.closed_after(self.silent(address), monotonic()), 0.5)
            for stream in strangers:
                self.assertLess(self.closed_after(stream, started), 2)
            deadline = monotonic() + 5
            while free._value != 16 and monotonic() < deadline:
                sleep(0.01)
            self.assertEqual(16, free._value, "every place comes back")

    def test_each_address_has_four_places_within_the_global_limit(self):
        from floati.cross_lan import LanListener, LanTransport

        transport = LanTransport(None, None)
        listener = LanListener(transport, None, None, None, None)
        entered = []

        def visit(addresses):
            if not addresses:
                return
            raw = mock.Mock()
            raw.getpeername.return_value = (addresses[0], 1234)
            def nested(*args):
                entered.append(addresses[0])
                visit(addresses[1:])
            with mock.patch.object(transport, "_accept", side_effect=nested):
                listener.authenticate(raw, 0, 1)

        four = ["192.0.2.1"] * 4
        visit(four + ["::ffff:192.0.2.1"])
        self.assertEqual(four, entered)
        entered.clear()
        addresses = [f"192.0.2.{number}" for number in range(1, 6) for _ in range(4)]
        visit(addresses)
        self.assertEqual(addresses[:16], entered)
        self.assertEqual({}, transport._pending_by_address)

    def test_every_ending_returns_its_place(self):
        peer, address, _, _ = self.serving()
        free = peer.transport._unauthenticated
        for name, payload in (("closed at once", b""), ("half a prefix", b"\x03" * 10), ("a wrong prefix", b"\x03" * 64)):
            with self.subTest(ending=name):
                stream = self.silent(address)
                stream.sendall(payload)
                stream.close()
        with mock.patch.object(type(peer.transport), "_accept", side_effect=RuntimeError("fixture")),\
                mock.patch("threading.excepthook"):
            self.closed_after(self.silent(address), monotonic())
        deadline = monotonic() + 8
        while free._value != 16 and monotonic() < deadline:
            sleep(0.01)
        self.assertEqual(16, free._value)

    def test_the_loop_outlives_a_connection_it_has_no_thread_for(self):
        peer, address, _, _ = self.serving()
        real = threading.Thread.start

        def none_left(thread):
            if getattr(thread._target, "__name__", "") == "arrive":
                raise RuntimeError("can't start new thread")
            real(thread)

        with mock.patch.object(threading.Thread, "start", none_left):
            self.assertLess(self.closed_after(self.silent(address), monotonic()), 3)
        held = self.silent(address)
        deadline = monotonic() + 4
        while peer.transport._unauthenticated._value == 16 and monotonic() < deadline:
            sleep(0.01)
        self.assertEqual(15, peer.transport._unauthenticated._value, "the listener went deaf")
        held.close()

    def test_stopping_ends_every_unfinished_handshake_at_once(self):
        peer, address, stop, running = self.serving()
        started = monotonic()
        strangers = [self.silent(address) for _ in range(4)]
        while peer.transport._unauthenticated._value > 12 and monotonic() - started < 5:
            sleep(0.01)
        stopped = monotonic()
        stop.set()
        for stream in strangers:
            self.assertLess(self.closed_after(stream, stopped), 2)
        running.result(timeout=5)
        self.assertLess(monotonic() - stopped, 3)

    def test_the_installed_listener_serves_and_reads_back_listening_then_inert(self):
        from floati.cross_lan import LanAddress
        from floati.cross_listen import serve

        server, listener = self.peer("S", 0)
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(pool.shutdown, wait=True)
        # Cleanups run last-in first: a failed assertion stops the listener before the pool waits on it.
        self.addCleanup(stop.set)
        running = pool.submit(serve, listener, ["127.0.0.1:0"], stop, Path(self.root.name))
        deadline = monotonic() + 10
        while not (self.registered(server)
                   and listener.authority.observe(self.registered(server)[0]) == "listening"):
            self.assertLess(monotonic(), deadline, "the listener never read back listening")
            self.assertFalse(running.done(), running.exception() if running.done() else None)
            stop.wait(0.01)
        record, = self.registered(server)
        from floati.cross_channel import channel_path

        channel = channel_path(listener.journal.directory)
        self.assertTrue(channel.is_socket(), "the listener did not open its local request channel")
        client, dialler = self.peer("T", 1, LanAddress("127.0.0.1", record["bound"]["port"]))
        status = dialler.send(lan._SEND, "first", peers._lan_request(client.pair),
                              deadline=monotonic() + 10, timestamp=peers._STAMP)
        self.assertEqual("refused_remote", status.outcome)
        stop.set()
        self.assertEqual([record["id"]], running.result(timeout=10))
        self.assertEqual("inert", listener.authority.observe(record))
        self.assertFalse(os.path.lexists(channel), "the channel outlived its listener")
        inbound, = [row for row in server.journal.read_committed(require_settled=True).records
                    if row["kind"] == "remote_inbound"]
        self.assertEqual("refused_remote_confirmed", listener.receipt(inbound["id"]).outcome)

    def test_a_bind_outside_the_approved_plan_refuses_with_the_ruled_cause(self):
        from floati.cross_listen import serve

        _, listener = self.peer("S", 0)
        root = Path(self.root.name)
        with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
            with self.assertRaises(ProtocolRefusal) as refused:
                serve(listener, ["127.0.0.1:9"], threading.Event(), root)
        self.assertEqual(("cross_lan_bind_unapproved", "127.0.0.1:9 is not an address approved for this folder.",
                          f"To listen there, run floati cross disable --root {root}, then "
                          f"floati cross enable --root {root} --listen 127.0.0.1:9."),
                         (refused.exception.code, refused.exception.detail, refused.exception.remedy))
