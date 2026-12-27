"""Loopback X12 and authenticated LAN lifecycle fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import errno
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase, mock
import socket
import ssl
import subprocess
import sys

from floati.cross_authority import Capability
from floati.cross_attended import approved_completion, approved_start
from floati.cross_gate import GateImage, GateOwner, replace_gate
from floati.cross_journal import CrossJournal, Storage
from floati.cross_pair_codes import direction_key, gate_prefix
from floati.cross_pair_storage import Opening, require_gate_owner
from floati.errors import ProtocolRefusal
from tests.cross_pair_fixtures import FixtureAnchor, seed_activation
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_cross_journal import ENABLE_ONE, _OwnedEnableInventory

_PAIR = "a" * 32
_ENABLE = ENABLE_ONE
_OWNER = GateOwner(f"cross-{_ENABLE}-g1", _ENABLE, 1, "c" * 32, _PAIR)
_ROOT = b"\x19" * 32
_SEND = Capability("L", _PAIR, verb="send")


def _deadline():
    return monotonic() + 4


def _has_tls13_runtime():
    return ssl.HAS_TLSv1_3 and bool(ssl.OP_NO_TICKET)


def _leaf(directory, label):
    key, cert = directory / (label + ".key"), directory / (label + ".pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-subj", "/CN=floati", "-days", "2", "-config", str(directory / "openssl.cnf"),
         "-extensions", "leaf", "-keyout", str(key), "-out", str(cert)],
        check=True, capture_output=True,
    )
    return cert, key, ssl.PEM_cert_to_DER_cert(cert.read_text())


class _Authority:
    """Fixture authority. Gate replacement and all socket bytes use production code."""
    def __init__(self, directory, pair, listen_port=0):
        from floati.cross_dial import TransportGrant
        from floati.cross_lan import GateState

        directory.mkdir()
        self.storage = Storage(directory)
        self.storage.create("gate-state", GateImage.empty(_OWNER.journal_id).provision(_OWNER).encoded())
        self.enabled = True
        self.endpoint = None
        self.attempts = set()
        self.opens = []
        self.before_open = lambda: None
        start = approved_start(
            _ENABLE, 1, "e" * 32,
            {"listen": [f"127.0.0.1:{listen_port}"], "root": str(directory), "store": "keychain", "unit": "none"},
            schema_version=2,
        )
        self.journal = CrossJournal(
            directory, storage=self.storage,
            anchor_store=FixtureAnchor(), enable_inventory=_OwnedEnableInventory(),
            enable_approval=lambda phase, body: body == start,
            prove_pair_material=lambda record, *, phase: (
                record["peer_der"] == pair.identity.peer_der.hex() and record["role"] == pair.role
            ),
            verify_endpoint=lambda record, owner: "bound" if owner is self else "pending",
            authenticate_open=lambda proof, stream: self.transport.authenticate_open(proof, stream),
            authorize_local_send=lambda cap, sender: cap == _SEND and sender == "sender",
            dial_prerequisites=lambda cap, outbound: self.enabled and self.pair.target is not None,
        )
        self.journal.create(_ENABLE, attended=start)
        assert self.journal.append(Capability("A", verb="enable"), approved_completion(start)).status == "committed"
        opening = Opening("d" * 32, _OWNER.ceremony_token, _ENABLE, 1, pair.role)
        opened = dict(opening.scope(), kind="cross_ceremony_opened", schema_version=1,
                      id=f"cross-ceremony-opened-{opening.opening_id}")
        assert self.journal.append(opening.capability(), opened).status == "committed"
        address = "127.0.0.1:0" if pair.target is None else f"{pair.target.host}:{pair.target.port}"
        activation = seed_activation(
            self.journal, opening, _PAIR, "peer",
            local_der=pair.identity.local_der, peer_der=pair.identity.peer_der,
            transport={"name": "direct", "address": address},
        )
        self.pair = replace(pair, grant=TransportGrant.from_activation(activation))
        self.state = GateState(self.storage, (self.pair,))
        self.outbound = None
        if pair.target is not None:
            request = {"verb": "send", "envelope_fields": {
                "v": 5, "kind": "message", "message_class": "normal", "pair_id": _PAIR,
                "direction": pair.outbound, "sender_node": "sender", "recipient_node": "peer",
                "reply_to": None, "repo": None, "sha": None, "doc": None, "note": "local request",
            }}
            self.outbound = self.journal.allocate_outbound(_SEND, "first", request, "2026-11-25T00:00:00.000Z")
            if self.outbound.status != "committed":
                raise AssertionError("fixture sender item did not publish")

    def current_gate(self, *, existing_open=False):
        if not self.enabled:
            raise ProtocolRefusal("cross_disabled", "fixture disabled")
        return self.state

    def lock(self):
        return self.journal._lock(exclusive=True)

    @contextmanager
    def gate_transaction(self):
        with self.lock():
            yield self.current_gate()

    def bind_allowed(self, address):
        return self.enabled and address.host == "127.0.0.1"

    def register_listener(self, approved, bound):
        if not self.bind_allowed(approved) or bound.host != "127.0.0.1":
            raise AssertionError("fixture bound outside loopback")
        binding = dict(approved={"host": approved.host, "port": approved.port},
                       bound={"host": bound.host, "port": bound.port}, dual_stack=False,
                       pid=1, start_token="fixture", socket_token="f" * 32)
        result = self.journal.register_listener(Capability("I", verb="endpoint_start"), "9" * 32, binding, owner=self)
        if result.status != "committed":
            raise AssertionError("fixture endpoint did not publish")
        self.endpoint = approved, result.record_id
        return result.record_id

    def listener_current(self, address, endpoint_id):
        return self.endpoint == (address, endpoint_id)

    def begin_local_dial(self, capability, record_id, sender):
        attempt = self.journal.begin_local_dial(capability, record_id, sender)
        self.attempts.add(attempt)
        return attempt

    def dial_current(self, dial):
        return self.enabled and dial in self.attempts

    def finish_local_dial(self, dial, code, diagnostic=None):
        return self.journal.finish_local_dial(dial, code, diagnostic)

    def discard_local_dial(self, dial):
        with self.lock():
            self.attempts.discard(dial)
            # This capability has no public journal cancellation API yet.
            self.journal._pending_dials.discard(dial)

    def dial(self):
        return self.transport.dial(_SEND, self.outbound.record_id, "sender", _deadline())

    def open_authenticated(self, proof, stream, *, dial=None):
        self.before_open()
        opened = self.journal.open_authenticated(proof, stream, dial=dial)
        self.opens.append((proof.copy(), opened))
        return opened

    def close_authenticated(self, opened):
        self.journal.close_authenticated(opened)


class CrossLanTests(TestCase):
    def test_attended_ssh_dial_uses_the_selected_stream_and_receipts_a_runtime_refusal(self):
        from types import SimpleNamespace
        from floati.cross_endpoint import run_endpoint
        from floati.cross_lan import LanTransport, StdioEndpoint, TlsIdentity, TlsRuntime
        from floati.cross_lan_tls import raw_receive, raw_send, read_exact
        from tests.cross_pair_fixtures import _run_pair

        show, join = _run_pair(Path(self.root.name), "transport", None, ((), ()), self.leaves)
        pair = join.active["pair_id"]
        caller = Capability("L", pair, verb="send")
        deadline = monotonic() + 20
        opens = []
        def open_ssh(target, *, bootstrap):
            self.assertEqual(("private-studio", False), (target.alias, bootstrap))
            opens.append(target)
            return SimpleNamespace(stream=client, close=client.close)

        def side(end):
            backend = end.backend
            def material(owner, record):
                backend.effects.require_record(owner.journal_id, record)
                cert, key, local = self.leaves[end.role]
                return backend.material.item.gate_root, TlsIdentity(cert, key, local, bytes.fromhex(record["peer_der"]))
            journal = CrossJournal(backend.directory, anchor_store=backend.anchor, enable_inventory=backend.inventory,
                                   enable_approval=lambda phase, row: row == backend.start,
                                   authorize_local_send=lambda cap, sender: cap == caller and sender == "local",
                                   dial_prerequisites=lambda *_: True,
                                   prove_pair_material=lambda record, **_: bool(material(backend.owner, record)),
                                   verify_endpoint=lambda record, owner: "stdio" if owner is backend else "unproved",
                                   authenticate_open=lambda proof, stream: transport.authenticate_open(proof, stream))
            transport = LanTransport(journal, TlsRuntime.current(), ssh_runtime=SimpleNamespace(open=open_ssh),
                                     pair_material=material)
            return journal, transport

        receiver, incoming = side(show)
        sender, outgoing = side(join)
        request = {"verb": "send", "envelope_fields": {
            "v": 5, "kind": "message", "message_class": "normal", "pair_id": pair, "direction": "T-to-S",
            "sender_node": "local", "recipient_node": "peer", "reply_to": None,
            "repo": None, "sha": None, "doc": None, "note": "fixture frame",
        }}
        source = sender.allocate_outbound(caller, "transport-test", request, "2026-11-26T00:00:00.000Z")
        if not TlsRuntime.current().tls13:
            with self.assertRaises(ProtocolRefusal) as refused:
                outgoing.dial(caller, source.record_id, "local", deadline)
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            row = sender.read_committed(require_settled=True).records[-1]
            self.assertEqual((refused.exception.refusal_detail["receipt_id"], "UNKNOWN", "cross_runtime_unsupported"),
                             (row["id"], row["outcome"], row["code"]))
            self.assertEqual([], opens)
            # Exercise journal/gate/stdio composition on this host after observing its real TLS refusal.
            # The fixture sends DER in the clear. It supplies no cryptographic qualification.
            class FixtureStream:
                evidence = "fixture identity exchange"
                def __init__(self, raw, identity, *, server, deadline):
                    self.raw = raw
                    raw_send(raw, len(identity.local_der).to_bytes(2, "big") + identity.local_der, deadline)
                    size = int.from_bytes(read_exact(self.receive, 2, deadline), "big")
                    self.peer = read_exact(self.receive, size, deadline)
                    if self.peer != identity.peer_der:
                        raise AssertionError("fixture peer identity differs")
                def peer_der(self):
                    return self.peer
                def send(self, data, deadline):
                    raw_send(self.raw, data, deadline)
                def receive(self, size, deadline):
                    return raw_receive(self.raw, size, deadline)

            patcher = mock.patch("floati.cross_lan.TlsStream", FixtureStream)
            patcher.start()
            self.addCleanup(patcher.stop)
            incoming._runtime = outgoing._runtime = SimpleNamespace(require=lambda: None)

        def receive(session):
            self.assertEqual(b"fixture frame", session._receive_frame(deadline))

        services = SimpleNamespace(start_stdio=lambda: StdioEndpoint(incoming, receiver, "fixture", owner=show.backend),
                                   serve_ingress=receive)
        client, server = socket.socketpair()
        with client, server, ThreadPoolExecutor(1) as worker:
            result = worker.submit(run_endpoint, "stdio", lambda: services, server.fileno(), server.fileno())
            with outgoing.dial(caller, source.record_id, "local", deadline) as session:
                session._send_frame(b"fixture frame", deadline)
            result.result(timeout=20)
        for journal in (sender, receiver):
            rows = journal.read_committed(require_settled=True).records
            self.assertEqual(1, sum(row["kind"] == "remote_session_opened" for row in rows))
            self.assertFalse(any(row["kind"] == "remote_peer_receipt" for row in rows))

    def _attended_session_pair(self, directory, *, cut=None, allow=("peer",)):
        from hashlib import sha256
        from secrets import token_hex
        from floati.cross_keystore import FixtureStore
        from floati.cross_lan import LanPairChannel, TlsRuntime
        from floati.cross_optin import _EnableInventory, _plan
        from floati.cross_pair_storage import JournalOpenings, PairFiles
        from floati.root import FloatiRoot
        from tests.cross_pair_fixtures import FixtureMaterial, FixturePairBackend, _run_pair
        from tests.test_cross_optin import Inventory

        runtime = TlsRuntime.current()
        if not runtime.tls13:
            with self.assertRaises(ProtocolRefusal) as refused:
                runtime.require()
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            return None

        class RootInventory(Inventory):
            def read(self, item, start, proof=None):
                if item == "gate":
                    raw = journal_gate(self.root)
                    if raw is None:
                        return "safe_absent", None
                    state = GateImage.decode(raw)
                    if state.journal_id != f"cross-{start['enable_id']}-g1":
                        return "unproved", None
                return super().read(item, start, proof)

            def create(self, item, start):
                if item == "gate":
                    self.root.resolve_relative("cross/gate-state").write_bytes(
                        GateImage.empty(f"cross-{start['enable_id']}-g1").encoded())
                super().create(item, start)

        def journal_gate(root):
            path = root.resolve_relative("cross/gate-state")
            return path.read_bytes() if path.exists() else None

        leaves = self.leaves

        class RootMaterial(FixtureMaterial):
            def promote(self, owner):
                self.promoted, self.staged = owner, None
                cert, key, _ = leaves[self.backend.role]
                self.leaf.write_bytes(cert.read_bytes())
                self.key.write_bytes(key.read_bytes())

            def read_files(self, owner):
                if self.promoted is None:
                    return None
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.load_cert_chain(self.leaf, self.key)
                fingerprint = sha256(ssl.PEM_cert_to_DER_cert(self.leaf.read_text())).hexdigest()
                return PairFiles(self.promoted, fingerprint, fingerprint)

        class RootPair(FixturePairBackend):
            def __init__(self, role, cut, directory, case):
                from threading import Lock

                self.role, self.cut, self.case = role, cut, case
                self.lock, self.order = Lock(), []
                self.root = FloatiRoot.open_direct_home(directory.with_name(role.lower()).resolve(), create=True)
                self.store = FixtureStore()
                effects = RootInventory()
                effects.root = self.root
                self.anchor = self.store.anchor
                self.start = approved_start(token_hex(16), 1, token_hex(16), _plan(self.root), schema_version=2)
                self.inventory = _EnableInventory(effects)
                self.owner = self.binding = self.final = self.effects = self.opening = None
                self.journal = self.fresh_journal()
                self.inventory.journal = self.journal
                self.directory = self.journal.directory
                self.journal.create(self.start["enable_id"], attended=self.start)
                result = self.journal.append(Capability("A", verb="enable"), approved_completion(self.start))
                if result.status != "committed":
                    raise AssertionError(result)
                self.storage = self.journal.storage
                self.charges, self.material = JournalOpenings(self.journal), RootMaterial(self)

            def fresh_journal(self, **providers):
                return CrossJournal.for_root(self.root, provenance=self.store, anchor_store=self.store.anchor,
                                             quota_store=self.store.quota, enable_inventory=self.inventory,
                                             enable_approval=lambda phase, body: body == self.start,
                                             prove_pair_material=self.prove_pair_material, **providers)

        show_socket, join_socket = socket.socketpair()
        with show_socket, join_socket:
            carriers = {"S": show_socket, "T": join_socket}

            def pairing_channel(role):
                cert, key, _ = leaves[role]
                return LanPairChannel(carriers[role], role, cert, key, runtime)

            show, join = _run_pair(directory, "transport", None, (allow, ()), leaves,
                                   backend_type=RootPair, channel_factory=pairing_channel)
        self.assertEqual(show.active["pair_id"], join.active["pair_id"])
        self.assertEqual(show.active["transcript_receipt_digest"], join.active["transcript_receipt_digest"])
        return show, join

    def test_remote_ask_receipts_and_interrupted_confirmation(self):
        from os import getpid
        from types import SimpleNamespace

        from floati.cross_lan import LanTransport, StdioEndpoint, TlsIdentity, TlsRuntime

        runtime = TlsRuntime.current()
        if not runtime.tls13:
            with self.assertRaises(ProtocolRefusal) as refused:
                runtime.require()
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            return

        def start_token():
            proc = Path("/proc/self/stat")
            if proc.exists():
                return proc.read_text().rsplit(")", 1)[1].split()[19]
            return f"{getpid()}-{process_started}"

        process_started = monotonic()
        for cut in (None, "receipt", "receipt_ack", "early", "wrong_direction", "denied", "listener"):
            with self.subTest(cut=cut), TemporaryDirectory(dir=self.root.name) as case:
                show, join = self._attended_session_pair(Path(case), cut=cut)
                pair = join.active["pair_id"]
                caller = Capability("L", pair, verb="ask")
                client, server = socket.socketpair()
                with client, server, ThreadPoolExecutor(1) as worker:
                    def side(end):
                        backend = end.backend
                        def material(owner, record):
                            backend.effects.require_record(owner.journal_id, record)
                            material = backend.material
                            local = ssl.PEM_cert_to_DER_cert(material.leaf.read_text())
                            return material.item.gate_root, TlsIdentity(material.leaf, material.key, local,
                                                                        bytes.fromhex(record["peer_der"]))
                        def verify(record, stream):
                            if (record["pid"] == getpid() and record["start_token"] == start_token()
                                and stream.fileno() >= 0 and stream.getpeername() == server.getpeername()):
                                stream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE)
                                return "stdio"
                            return "unproved"
                        journal = backend.fresh_journal(
                            authorize_local_send=lambda cap, sender: cap == caller and sender == "local",
                            dial_prerequisites=lambda cap, row: cap == caller and row["pair_id"] == pair,
                            verify_endpoint=verify,
                            authenticate_open=lambda proof, stream: transport.authenticate_open(proof, stream),
                        )
                        transport = LanTransport(journal, runtime, pair_material=material, ssh_runtime=SimpleNamespace(
                            open=lambda target, *, bootstrap: SimpleNamespace(stream=client, close=client.close)))
                        return journal, transport

                    receiver, incoming = side(show)
                    sender, outgoing = side(join)
                    def intent(journal, direction):
                        return journal.allocate_outbound(caller, "ask", {"verb": "ask", "envelope_fields": {
                            "v": 5, "kind": "ask_question", "message_class": "normal", "pair_id": pair,
                            "direction": direction, "sender_node": "local",
                            "recipient_node": "other" if cut == "denied" else "peer", "reply_to": None,
                            "repo": None, "sha": None, "doc": None, "note": "What is the current result?",
                        }}, "2026-11-26T00:00:00.000Z")

                    dial_source = intent(sender, "T-to-S")
                    source = intent(receiver, "S-to-T") if cut == "listener" else dial_source
                    endpoint = StdioEndpoint(incoming, receiver, start_token(), owner=server)

                    from floati.cross_session import serve_ingress, send_outbound, receipt_status
                    from floati.cross_lan import LanSession
                    from floati.framing import decode_frames, encode_frame

                    deadline = monotonic() + 15
                    original_send = LanSession._send_frame
                    def send(session, payload, until):
                        frame, = decode_frames(payload + b"\n")
                        if frame["t"] == cut:
                            session.close()
                            raise EOFError
                        if frame["t"] == "reconcile" and frame["phase"] in ("summary", "inventory"):
                            if cut == "early":
                                row = next(row for row in sender.read_committed().records if row["id"] == source.record_id)
                                frame = dict(t="envelope", envelope=row["envelope"], envelope_digest=row["envelope_digest"])
                            elif cut == "wrong_direction":
                                frame["direction"] = "S-to-T"
                            payload = encode_frame(frame)[:-1]
                        original_send(session, payload, until)

                    def serve():
                        with endpoint.accept(server, deadline) as session:
                            if cut == "listener":
                                return send_outbound(session, caller, source.record_id, "local", deadline=deadline)
                            return serve_ingress(session)

                    with mock.patch.object(LanSession, "_send_frame", send):
                        result = worker.submit(serve)
                        with outgoing.dial(caller, dial_source.record_id, "local", deadline) as session:
                            if cut == "listener":
                                receiver_status = serve_ingress(session)
                                sender_status = result.result(timeout=15)
                                receiver, sender = sender, receiver
                            else:
                                sender_status = send_outbound(session, caller, source.record_id, "local", deadline=deadline)
                                receiver_status = result.result(timeout=15)

                receiver_rows = receiver.read_committed(require_settled=True).records
                sender_rows = sender.read_committed(require_settled=True).records
                inbounds = [row for row in receiver_rows if row["kind"] == "remote_inbound"]
                witnesses = [row for row in sender_rows if row["kind"] == "remote_peer_receipt"]
                self.assertFalse(any(row["kind"] in {"remote_presented", "remote_local_ack"}
                                     for row in receiver_rows))
                if cut in {"early", "wrong_direction"}:
                    self.assertEqual(("UNKNOWN", "cross_frame_refused"), (receiver_status.outcome, receiver_status.code))
                    self.assertEqual("UNKNOWN", sender_status.outcome)
                    self.assertEqual(([], []), (inbounds, witnesses))
                    continue
                inbound, = inbounds
                expected = {
                    None: ("received_confirmed", "delivered_remote"),
                    "listener": ("received_confirmed", "delivered_remote"),
                    "denied": ("refused_remote_confirmed", "refused_remote"),
                    "receipt": ("UNKNOWN", "UNKNOWN"),
                    "receipt_ack": ("UNKNOWN", "delivered_remote"),
                }[cut]
                self.assertEqual(expected, (receipt_status(receiver, inbound["id"]).outcome,
                                            receipt_status(sender, source.record_id).outcome))
                self.assertEqual(expected[1], sender_status.outcome)
                if cut == "denied":
                    self.assertEqual({"refused": {"code": "cross_node_not_allowed"}}, inbound["receipt_body"]["result"])
                    self.assertNotIn("envelope", inbound)
                self.assertEqual(0 if cut == "receipt" else 1, len(witnesses))
                for witness in witnesses:
                    self.assertEqual((inbound["receipt_body"], inbound["receipt_digest"]),
                                     (witness["receipt_body"], witness["receipt_digest"]))

    def _session_witness(self, *, allow=("peer",)):
        from floati.cross_lan import TlsRuntime

        runtime = TlsRuntime.current()
        if not runtime.tls13:
            with self.assertRaises(ProtocolRefusal) as refused:
                runtime.require()
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            return None
        directory = Path(self.root.name) / "paired"
        directory.mkdir()
        show, join = self._attended_session_pair(directory, allow=allow)
        return show.backend, join.backend, join.active["pair_id"]

    def _session_intent(self, journal, caller, key, *, recipient="peer"):
        result = journal.allocate_outbound(caller, str(key), {"verb": "send", "envelope_fields": {
            "v": 5, "kind": "message", "message_class": "normal", "pair_id": caller.pair_id,
            "direction": "T-to-S", "sender_node": "local", "recipient_node": recipient,
            "repo": None, "sha": None, "doc": None, "note": "Reconciliation witness", "reply_to": None,
        }}, "2026-11-26T00:00:00.000Z")
        self.assertIn(result.status, {"committed", "existing"})
        return result.record_id

    def _session_journal(self, backend, caller, **providers):
        return backend.fresh_journal(
            authorize_local_send=lambda cap, sender: cap == caller and sender == "local",
            dial_prerequisites=lambda cap, row: cap == caller and row["pair_id"] == caller.pair_id,
            **providers,
        )

    def _session_exchange(self, roots, caller, source, *, page=0, scan_id=None, drop=None, peer=None):
        import os
        import multiprocessing
        from types import SimpleNamespace

        from floati.cross_lan import LanTransport, StdioEndpoint, TlsIdentity, TlsRuntime
        from floati.cross_session import send_outbound, serve_ingress
        from floati.framing import decode_frames

        from floati.cross_installed import observe_stdio
        from floati.quiet_window import NativeHost

        def build(backend, **providers):
            def material(owner, record):
                backend.effects.require_record(owner.journal_id, record)
                files = backend.material
                local = ssl.PEM_cert_to_DER_cert(files.leaf.read_text())
                return files.item.gate_root, TlsIdentity(files.leaf, files.key, local,
                                                        bytes.fromhex(record["peer_der"]))

            journal = self._session_journal(
                backend, caller, authenticate_open=lambda proof, stream: transport.authenticate_open(proof, stream),
                **providers,
            )
            transport = LanTransport(journal, TlsRuntime.current(), pair_material=material, ssh_runtime=SimpleNamespace(
                open=lambda target, *, bootstrap: SimpleNamespace(stream=client, close=client.close)))
            return journal, transport

        receiver, sender, _ = roots
        process_context = multiprocessing.get_context("fork")
        report, reply = process_context.Pipe(duplex=False)
        client, server = socket.socketpair()
        deadline = monotonic() + 20

        def consume():
            client.close()
            report.close()
            try:
                def verify(record, stream):
                    observed = observe_stdio(record)
                    if observed != "stdio":
                        return observed
                    if (record["pid"] == os.getpid() and stream is server
                        and stream.getsockopt(socket.SOL_SOCKET, socket.SO_TYPE) == socket.SOCK_STREAM):
                        stream.getpeername()
                        return "stdio"
                    return "unproved"

                journal, transport = build(receiver, verify_endpoint=verify)
                endpoint = StdioEndpoint(transport, journal, NativeHost().identity(os.getpid()), owner=server)
                with endpoint.accept(server, deadline) as session:
                    status = serve_ingress(session)
                reply.send(status)
            except BaseException as exc:
                reply.send(repr(exc))
            finally:
                reply.close()
                server.close()

        process = process_context.Process(target=consume)
        with client, server, report, reply:
            process.start()
            server.close()
            reply.close()
            try:
                _, outgoing = build(sender)
                with outgoing.dial(caller, source, "local", deadline) as session:
                    if peer is None:
                        if drop is not None:
                            send = session._send_frame

                            def interrupt(payload, until):
                                frame, = decode_frames(payload + b"\n")
                                if frame["t"] == drop:
                                    session.close()
                                    raise EOFError
                                send(payload, until)

                            session._send_frame = interrupt
                        status = send_outbound(session, caller, source, "local", deadline=deadline,
                                               page=page, scan_id=scan_id)
                    else:
                        status = peer(session, deadline)
            finally:
                client.close()
                process.join(timeout=25)
            self.assertEqual(0, process.exitcode)
            self.assertTrue(report.poll())
            receiver_status = report.recv()
            self.assertFalse(isinstance(receiver_status, str), receiver_status)
        process.close()
        return status, receiver_status

    def test_reconciles_multiple_pages_only_after_checked_final_page(self):
        roots = self._session_witness()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        journal = self._session_journal(sender, caller)
        first = self._session_intent(journal, caller, 1)
        self.assertEqual("delivered_remote", self._session_exchange(roots, caller, first)[0].outcome)
        for number in range(2, 258):
            target = self._session_intent(journal, caller, number)
        # Equal histories need no page, so make the summary differ: then the scan runs as it always did.
        from floati import cross_session

        summary = cross_session._summary
        patcher = mock.patch.object(cross_session, "_summary",
                                    lambda header, pages: dict(summary(header, pages), count=2))
        patcher.start()
        self.addCleanup(patcher.stop)
        page, _ = self._session_exchange(roots, caller, target)
        self.assertEqual(("cross_reconcile_incomplete", 1), (page.code, page.next_page))
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual([1], [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])
        self.assertEqual(page, self._session_exchange(roots, caller, target)[0])
        final, _ = self._session_exchange(roots, caller, target, page=page.next_page, scan_id=page.scan_id)
        self.assertEqual("delivered_remote", final.outcome)
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual([1, 257], [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])
        sender_rows = journal.read_committed(require_settled=True).records
        last_receipt = next(r for r in sender_rows if r["kind"] == "remote_peer_receipt" and r["delivery_seq"] == 257)
        self.assertEqual(last_receipt["receipt_digest"],
                         next(r["receipt_digest"] for r in rows if r.get("delivery_seq") == 257 and r["kind"] == "remote_inbound"))

    def test_equal_histories_past_one_page_take_one_connection(self):
        roots = self._session_witness()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        journal = self._session_journal(sender, caller)
        self.assertEqual("delivered_remote", self._session_exchange(
            roots, caller, self._session_intent(journal, caller, 1))[0].outcome)
        for number in range(2, 258):  # 257 in all: today's scan would need two connections.
            target = self._session_intent(journal, caller, number)
        self.assertEqual("delivered_remote", self._session_exchange(roots, caller, target)[0].outcome)
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual([1, 257], [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])
        self.assertEqual([], [r for r in rows if r["kind"] == "remote_reconcile_progress"])

    def test_restarted_consumer_completes_exactly_once_after_lost_ack(self):
        from floati.cross_session import receipt_status

        roots = self._session_witness()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        journal = self._session_journal(sender, caller)
        first = self._session_intent(journal, caller, 1)
        self.assertEqual("delivered_remote", self._session_exchange(roots, caller, first, drop="receipt_ack")[0].outcome)
        inbound, = [r for r in receiver.fresh_journal().read_committed(require_settled=True).records
                    if r["kind"] == "remote_inbound"]
        self.assertEqual("UNKNOWN", receipt_status(receiver.fresh_journal(), inbound["id"]).outcome)
        result, remote = self._session_exchange(roots, caller, first)
        self.assertEqual("closed", remote.outcome, remote.code)
        self.assertEqual(inbound["receipt_id"], result.receipt_id)
        self.assertEqual("received_confirmed", receipt_status(receiver.fresh_journal(), inbound["id"]).outcome)
        second = self._session_intent(journal, caller, 2)
        self.assertEqual("delivered_remote", self._session_exchange(roots, caller, second)[0].outcome)
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual([1, 2], [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])
        self.assertEqual([1, 2], [r["delivery_seq"] for r in rows if r["kind"] == "remote_receipt_confirmed"])

    def test_pruned_pair_retains_exact_outcome_without_republishing(self):
        from floati.cross_session import receipt_status

        roots = self._session_witness(allow=())
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        prune = Capability("L", pair, verb="prune")
        journal = self._session_journal(sender, caller)
        first = self._session_intent(journal, caller, 1)
        initial, _ = self._session_exchange(roots, caller, first)
        self.assertEqual("refused_remote", initial.outcome)
        self.assertEqual(1, receiver.fresh_journal().prune_receiver(prune, "T-to-S", 1)["frontier"])
        second = self._session_intent(journal, caller, 2)
        self.assertEqual("refused_remote", self._session_exchange(roots, caller, second)[0].outcome)
        self.assertEqual(1, journal.prune_sender(prune, "T-to-S", 1)["floor"])

        receiver_rows = receiver.fresh_journal().read_committed(require_settled=True).records
        sender_rows = journal.read_committed(require_settled=True).records
        checkpoint, = [r for r in receiver_rows if r["kind"] == "cross_prune_checkpoint"]
        frontier, = [r for r in sender_rows if r["kind"] == "remote_reconcile_frontier"]
        self.assertEqual((checkpoint["frontier"], checkpoint["checkpoint_digest"]),
                         (frontier["frontier"], frontier["checkpoint_digest"]))
        self.assertEqual([2], [r["delivery_seq"] for r in receiver_rows if r["kind"] == "remote_inbound"])
        self.assertEqual([2], [r["delivery_seq"] for r in sender_rows if r["kind"] == "remote_outbound"])
        self.assertEqual(first, self._session_intent(journal, caller, 1))
        self.assertEqual(initial, receipt_status(self._session_journal(sender, caller), first))

    def test_pair_rate_is_enforced_across_receiver_processes(self):
        from datetime import datetime, timezone
        from floati import cross_session

        roots = self._session_witness(allow=())
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        journal = self._session_journal(sender, caller)

        class FixedClock(datetime):
            seconds = 0

            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 28, second=cls.seconds, tzinfo=timezone.utc)

        with mock.patch.object(cross_session, "datetime", FixedClock):
            statuses = []
            for number in range(1, 12):
                source = self._session_intent(journal, caller, number)
                statuses.append(self._session_exchange(roots, caller, source)[0])
        self.assertEqual(["refused_remote"] * 10, [status.outcome for status in statuses[:10]])
        self.assertEqual(("transient_refused", "cross_rate_limited"), (statuses[-1].outcome, statuses[-1].code))
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual(list(range(1, 11)), [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])
        prune = Capability("L", pair, verb="prune")
        self.assertEqual(10, receiver.fresh_journal().prune_receiver(prune, "T-to-S", 10)["frontier"])
        with mock.patch.object(cross_session, "datetime", FixedClock):
            result, _ = self._session_exchange(roots, caller, source)
            self.assertEqual(("transient_refused", "cross_rate_limited"), (result.outcome, result.code))
            FixedClock.seconds = 2
            self.assertEqual("refused_remote", self._session_exchange(roots, caller, source)[0].outcome)

    def test_pair_refuses_an_envelope_beyond_the_gap_budget(self):
        from floati.cross_coordinates import digest, enc, envelope_id
        from floati.framing import decode_frames, encode_frame

        roots = self._session_witness()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        journal = self._session_journal(sender, caller)
        first = self._session_intent(journal, caller, 1)
        outbound = next(r for r in journal.read_committed().records if r["id"] == first)

        def peer(session, deadline):
            def send(frame):
                session._send_frame(encode_frame(frame)[:-1], deadline)

            def read():
                frame, = decode_frames(session._receive_frame(deadline) + b"\n")
                return frame

            direction = "T-to-S"
            sequence = 1026
            envelope = dict(outbound["envelope"], seq=sequence, envelope_id=envelope_id(pair, direction, sequence))
            witness = digest(enc(b"floati-remote-envelope-v5"), enc(encode_frame(envelope)[:-1]))
            header = dict(pair_id=pair, direction=direction, frontier=0, checkpoint_digest=None)
            page = dict(page=0, last=True, receipted=[], outstanding=[[sequence, witness]])
            start = digest(enc(b"floati-reconcile-start-v6"), enc(encode_frame(header)[:-1]))
            scan = digest(enc(b"floati-reconcile-page-v6"), enc(bytes.fromhex(start)), enc(encode_frame(page)[:-1]))
            send(dict(t="hello", v=7, pair_id=pair, role="T"))
            send(dict(t="reconcile", phase="inventory", scan_id=scan, **header, **page))
            self.assertEqual("checked", read()["phase"])
            send(dict(t="envelope", envelope=envelope, envelope_digest=witness))
            response = read()
            send({"t": "bye"})
            return response

        response, _ = self._session_exchange(roots, caller, first, peer=peer)
        self.assertEqual(("refusal", "cross_rate_limited", 1026),
                         (response.get("t"), response.get("code"), response.get("seq")))
        self.assertEqual("delivered_remote", self._session_exchange(roots, caller, first)[0].outcome)
        rows = receiver.fresh_journal().read_committed(require_settled=True).records
        self.assertEqual([1], [r["delivery_seq"] for r in rows if r["kind"] == "remote_inbound"])

    def test_pairing_without_a_local_mechanism_refuses_before_opening_the_window(self):
        from unittest.mock import Mock
        from floati.cross_pair import Pairing

        backend, surface, connect = Mock(), Mock(), Mock()
        with self.assertRaises(ProtocolRefusal) as refused:
            Pairing(backend).run("T", surface, connect, label="peer", address="desk", label_hint="local")
        self.assertEqual("cross_transport_grant_unproved", refused.exception.code)
        backend.exclusive.assert_not_called()
        connect.assert_not_called()

    @classmethod
    def setUpClass(cls):
        # The canonical fixture root (tests/temp_roots.py), never TMPDIR: on Darwin the parallel runner deliberately
        # spells TMPDIR through the <temp> alias, and an installed cross folder is canonical (FloatiRoot resolves its
        # home), so the product's channel lookup rightly refuses a symlinked spelling.
        temporary = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        (cls.directory / "openssl.cnf").write_text(
            "[req]\ndistinguished_name=dn\n[dn]\n[leaf]\n"
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
            "extendedKeyUsage=serverAuth,clientAuth\nsubjectKeyIdentifier=hash\n",
            encoding="ascii",
        )
        cls.leaves = {role: _leaf(cls.directory, role) for role in ("S", "T")}

    def setUp(self):
        self.root = TemporaryDirectory(dir=self.directory)
        self.addCleanup(self.root.cleanup)
        self._fixture_index = 0

    def _side(self, role, target=None, listen_port=0):
        from floati.cross_lan import GatePair, LanTransport, TlsIdentity, TlsRuntime

        cert, key, local = self.leaves[role]
        peer = self.leaves["T" if role == "S" else "S"][2]
        pair = GatePair(_OWNER, role, _ROOT, TlsIdentity(cert, key, local, peer), target, 0, 1)
        owner = _Authority(Path(self.root.name) / f"{role}-{self._fixture_index}", pair, listen_port)
        owner.transport = LanTransport(owner, TlsRuntime.current())
        return owner

    def _listen(self):
        from floati.cross_lan import LanAddress

        server = self._side("S")
        listener = server.transport.listen(LanAddress("127.0.0.1", 0))
        self.addCleanup(listener.close)
        return server, listener

    @contextmanager
    def _assert_runtime_refusal_before_socket(self):
        with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
            with self.assertRaises(ProtocolRefusal) as refused:
                yield
        self.assertEqual("cross_runtime_unsupported", refused.exception.code)

    def _assert_lan_runtime_refusal(self, *, dial=False):
        from floati.cross_lan import LanAddress

        server = self._side("S")
        address = LanAddress("127.0.0.1", 0)
        before = server.storage.read("gate-state")
        with self._assert_runtime_refusal_before_socket():
            server.transport.listen(address)
        self.assertEqual(before, server.storage.read("gate-state"))
        if dial:
            # A selected target and a published outbound item make this a
            # valid dial even though the runtime cannot start the listener.
            client = self._side("T", LanAddress("127.0.0.1", 1))
            before = client.storage.read("gate-state")
            with self._assert_runtime_refusal_before_socket():
                client.dial()
            self.assertEqual(before, client.storage.read("gate-state"))

    def test_a_live_listener_keeps_its_port_and_on_linux_a_dead_one_gives_it_back_at_once(self):
        from floati.cross_lan import LanAddress

        if not _has_tls13_runtime():
            self._assert_lan_runtime_refusal()
            return
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        address = LanAddress("127.0.0.1", port)
        listener = self._side("S", listen_port=port).transport.listen(address)
        self.addCleanup(listener.close)
        self._fixture_index += 1
        with self.assertRaises(OSError) as refused:
            self._side("S", listen_port=port).transport.listen(address)
        self.assertEqual(errno.EADDRINUSE, refused.exception.errno, "a second live listener took the port")
        with socket.create_connection(("127.0.0.1", port), 5) as client:
            listener.take(monotonic() + 5).close()  # This side closes first, as a dead listener's kernel does.
            self.assertEqual(b"", client.recv(1))
        listener.close()
        if sys.platform == "linux":
            self._fixture_index += 1  # The next listener process: the fixture authority registers one endpoint each.
            self._side("S", listen_port=port).transport.listen(address).close()

    def test_default_disabled_and_runtime_mismatch_allocate_no_socket(self):
        from floati.cross_lan import LanAddress, LanTransport, TlsRuntime

        owner = self._side("S")
        address = LanAddress("127.0.0.1", 0)
        owner.enabled = False
        with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
            with self.assertRaises(ProtocolRefusal) as disabled:
                owner.transport.listen(address)
        # Runtime qualification precedes the authority check.
        expected = "cross_disabled" if _has_tls13_runtime() else "cross_runtime_unsupported"
        self.assertEqual(expected, disabled.exception.code)
        with mock.patch.object(ssl, "HAS_TLSv1_3", False):
            with self._assert_runtime_refusal_before_socket():
                LanTransport(owner, TlsRuntime.current()).listen(address)
            self._fixture_index += 1
            self._assert_lan_runtime_refusal(dial=True)
        owner.enabled = True
        bad = LanTransport(owner, replace(TlsRuntime.current(), library="unqualified"))
        with self._assert_runtime_refusal_before_socket():
            bad.listen(address)

    def test_a_connect_that_is_never_answered_gives_up_after_ten_seconds(self):
        import select
        from floati import cross_lan
        from floati.cross_lan import LanAddress

        # A real address that never answers: its queue is full, so the host drops every further connect.
        with socket.socket() as full:
            full.bind(("127.0.0.1", 0))
            full.listen(0)
            waiting = []
            self.addCleanup(lambda: [stream.close() for stream in waiting])
            for _ in range(64):
                stream = socket.socket()
                waiting.append(stream)
                stream.setblocking(False)
                stream.connect_ex(full.getsockname())
                if not select.select([], [stream], [], 0.2)[1]:
                    break
            else:
                self.skipTest("this host answers every connect to a full queue")
            asked = []

            def quick(reads, writes, errors, timeout):
                asked.append(timeout)
                return select.select(reads, writes, errors, 0.05)

            for budget, low, high in ((60, 9, 10), (4, 3, 4)):
                with self.subTest(left_of_the_send=budget):
                    self._fixture_index += 1
                    client = self._side("T", LanAddress(*full.getsockname()))
                    del asked[:]
                    with mock.patch.object(cross_lan, "select", mock.Mock(select=quick)),\
                            self.assertRaises(ProtocolRefusal) as failed:
                        client.transport.dial(_SEND, client.outbound.record_id, "sender", monotonic() + budget)
                    self.assertEqual("cross_transport_unreachable", failed.exception.code)
                    self.assertEqual(1, len(asked), asked)
                    self.assertTrue(low < asked[0] <= high, asked)

    def test_historical_pair_cannot_use_an_advertised_address_as_a_transport_grant(self):
        from floati.cross_lan import GatePair, LanAddress, TlsIdentity, dial_target

        cert, key, local = self.leaves["S"]
        identity = TlsIdentity(cert, key, local, self.leaves["T"][2])
        historical = GatePair(_OWNER, "S", _ROOT, identity, LanAddress("127.0.0.1", 22), 0, 1)
        with self.assertRaises(ProtocolRefusal) as refused:
            dial_target(historical)
        self.assertEqual("cross_transport_grant_unproved", refused.exception.code)

    def test_unpaired_probes_receive_zero_bytes_and_leave_gate_untouched(self):
        if not _has_tls13_runtime():
            self._assert_lan_runtime_refusal()
            return
        server, listener = self._listen()
        before = server.storage.read("gate-state")
        key = direction_key(_ROOT, bytes.fromhex(_PAIR), "T-to-S")
        valid = gate_prefix(key, 1)
        probes = {
            "EOF": b"", "short": valid[:63], "unknown key": gate_prefix(b"\xff" * 32, 1),
            "wrong version": b"\x02" + valid[1:], "reserved": valid[:1] + b"\x01" + valid[2:],
            "overflow": valid[:24] + (1 << 53).to_bytes(8, "big") + valid[32:],
        }
        with ThreadPoolExecutor(max_workers=1) as pool:
            for label, probe in probes.items():
                with self.subTest(label=label):
                    future = pool.submit(listener.accept, _deadline())
                    with socket.create_connection((listener.address.host, listener.address.port), timeout=4) as peer:
                        peer.sendall(probe)
                        peer.shutdown(socket.SHUT_WR)
                        self.assertEqual(b"", peer.recv(4096))
                    self.assertIsNone(future.result(timeout=4))
        self.assertEqual([], server.opens)
        self.assertEqual(before, server.storage.read("gate-state"))

    def test_paired_dial_and_listener_publish_their_own_live_open(self):
        if not _has_tls13_runtime():
            self._assert_lan_runtime_refusal(dial=True)
            return
        server, listener = self._listen()
        client = self._side("T", listener.address)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(listener.accept, _deadline())
            with client.dial() as dialled:
                with future.result(timeout=4) as accepted:
                    self.assertIs(client.opens[0][1], dialled.opened)
                    self.assertIs(server.opens[0][1], accepted.opened)
                    self.assertEqual("TLSv1.3", dialled.tls.version)
                    for owner, side in ((server, "listener"), (client, "dialler")):
                        rows = owner.journal.read_committed(require_settled=True).records
                        kind = "remote_endpoint_registered" if side == "listener" else "remote_transport_attempt"
                        reference, = (row["id"] for row in rows if row["kind"] == kind)
                        body, opened = owner.opens[0]
                        self.assertEqual((side, reference, 1),
                                         (body["local_side"], body["owner_id"], body["gate_counter"]))
                        with owner.lock():
                            self.assertTrue(owner.transport.authenticate_open(body, opened.stream))
                            self.assertFalse(owner.transport.authenticate_open(dict(body, gate_counter=2), opened.stream))
                            self.assertFalse(owner.transport.authenticate_open(body, object()))
        body, opened = server.opens[0]
        with server.lock():
            self.assertFalse(server.transport.authenticate_open(body, opened.stream))
        self.assertNotEqual(client.opens[0][0]["stream_id"], body["stream_id"])
        image = GateImage.decode(server.storage.read("gate-state"))
        self.assertEqual(1, require_gate_owner(image, _OWNER, "T-to-S")[1])

        with ThreadPoolExecutor(max_workers=1) as pool:
            replay = pool.submit(listener.accept, _deadline())
            with socket.create_connection((listener.address.host, listener.address.port), timeout=4) as peer:
                peer.sendall(gate_prefix(direction_key(_ROOT, bytes.fromhex(_PAIR), "T-to-S"), 1))
                self.assertEqual(b"", peer.recv(4096))
            self.assertIsNone(replay.result(timeout=4))
        self.assertEqual(1, len(server.opens))

    def test_stop_after_tls_refuses_listener_open(self):
        if not _has_tls13_runtime():
            self._assert_lan_runtime_refusal(dial=True)
            return
        server, listener = self._listen()
        client = self._side("T", listener.address)

        def stop():
            result = server.journal.append(Capability("L", verb="disable"), dict(
                schema_version=1, kind="cross_optin", phase="disable_started", cause="local",
                id=f"cross-optin-{_ENABLE}-disable-started", enable_id=_ENABLE, enable_generation=1,
            ))
            self.assertEqual("committed", result.status)
            server.enabled = False

        server.before_open = stop
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(listener.accept, _deadline())
            with client.dial():
                self.assertIsNone(future.result(timeout=4))
        self.assertEqual([], server.opens)
        self.assertEqual(1, require_gate_owner(GateImage.decode(server.storage.read("gate-state")),
                                              _OWNER, "T-to-S")[1])

    def test_silent_gate_close_retries_once_and_burns_both_reservations(self):
        from floati.cross_coordinates import MAX_INTEGER

        for high, should_open in ((7, True), (MAX_INTEGER, False)):
            with self.subTest(high=high):
                self._fixture_index += 1
                if not _has_tls13_runtime():
                    self._assert_lan_runtime_refusal(dial=True)
                    continue
                server, listener = self._listen()
                client = self._side("T", listener.address)
                image = GateImage.decode(server.storage.read("gate-state"))
                replace_gate(server.storage, image, image.advance(_OWNER, "T-to-S", "in_hwm", high))

                def accept_twice():
                    self.assertIsNone(listener.accept(_deadline()))
                    return listener.accept(_deadline())

                with ThreadPoolExecutor(max_workers=1) as pool:
                    accepted = pool.submit(accept_twice)
                    if should_open:
                        with client.dial(), accepted.result(timeout=4):
                            self.assertEqual(1 + 2**20, client.opens[0][0]["gate_counter"])
                    else:
                        with self.assertRaises(ProtocolRefusal) as stopped:
                            client.dial()
                        self.assertEqual("cross_peer_silent_close", stopped.exception.code)
                        self.assertIsNone(accepted.result(timeout=4))
                client_image = GateImage.decode(client.storage.read("gate-state"))
                self.assertEqual(2 + 2**20, require_gate_owner(client_image, _OWNER, "T-to-S")[0])
                rows = client.journal.read_committed(require_settled=True).records
                attempts = [row for row in rows if row["kind"] == "remote_transport_attempt"]
                started = [row for row in attempts if row["schema_version"] == 1]
                outcomes = [row for row in attempts if row["schema_version"] == 2]
                self.assertEqual(2, len(started))
                self.assertEqual([row["id"] for row in started[:1 if should_open else 2]],
                                 [row["attempt_id"] for row in outcomes])
                self.assertTrue(all((row["outcome"], row["code"]) == ("UNKNOWN", "cross_peer_silent_close")
                                    for row in outcomes))
                self.assertEqual(int(should_open), sum(row["kind"] == "remote_session_opened" for row in rows))

    def test_gate_approved_but_missing_client_leaf_emits_no_application_bytes(self):
        if not _has_tls13_runtime():
            self._assert_lan_runtime_refusal()
            return
        server, listener = self._listen()
        # The admitted-prefix fixture represents the named first-presenter case.
        # It carries the real pair prefix and no client credential.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_3
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with ThreadPoolExecutor(max_workers=1) as pool:
            accepted = pool.submit(listener.accept, _deadline())
            with socket.create_connection((listener.address.host, listener.address.port), timeout=4) as raw:
                key = direction_key(_ROOT, bytes.fromhex(_PAIR), "T-to-S")
                raw.sendall(gate_prefix(key, 1))
                with ctx.wrap_socket(raw) as unpaired:
                    self.assertEqual(self.leaves["S"][2], unpaired.getpeercert(binary_form=True))
                    try:
                        self.assertEqual(b"", unpaired.recv(4096))
                    except ssl.SSLError:
                        pass
            self.assertIsNone(accepted.result(timeout=4))
        self.assertEqual([], server.opens)

    def test_pair_channel_proves_leaves_on_the_selected_stream(self):
        from floati.cross_lan import LanPairChannel, TlsRuntime

        if not _has_tls13_runtime():
            for role in ("S", "T"):
                with self.subTest(role=role):
                    stream = mock.Mock(spec=socket.socket)
                    cert, key, _ = self.leaves[role]
                    with self._assert_runtime_refusal_before_socket():
                        LanPairChannel(stream, role, cert, key, TlsRuntime.current())
                    self.assertEqual([], stream.mock_calls)
            return

        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            with socket.create_connection(listener.getsockname(), timeout=4) as dialled:
                accepted, _ = listener.accept()
                with accepted, ThreadPoolExecutor(max_workers=1) as pool:
                    channels = {}
                    for role, stream in (("S", accepted), ("T", dialled)):
                        cert, key, _ = self.leaves[role]
                        channels[role] = LanPairChannel(stream, role, cert, key, TlsRuntime.current())
                        self.addCleanup(channels[role].close)
                    channels["S"].send(b'{"t":"commit"}', _deadline())
                    self.assertEqual(b'{"t":"commit"}', channels["T"].receive(_deadline()))
                    s_der, t_der = (self.leaves[role][2] for role in ("S", "T"))
                    server = pool.submit(channels["S"].authenticate, role="S", local_der=s_der,
                                         peer_der=t_der, deadline=_deadline())
                    self.assertEqual(s_der, channels["T"].authenticate(role="T", local_der=t_der,
                                                                       peer_der=s_der, deadline=_deadline()))
                    self.assertEqual(t_der, server.result(timeout=4))
                    channels["T"].send(b'{"t":"final_T"}', _deadline())
                    self.assertEqual(b'{"t":"final_T"}', channels["S"].receive(_deadline()))
