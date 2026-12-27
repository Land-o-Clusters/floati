"""Installed peer traffic behind the key store: the LAN listener authority, receipts and the consumer.

Every flow here goes through the installed composition (`floati.cross_peer.InstalledPeer`)
and real TLS 1.3 on loopback. The fixture pieces are the pair material (the pairing
owner's seam) and, for the SSH route, one forked receiver process per connection, as
the installed `cross endpoint --stdio` runs. A runtime without TLS 1.3 proves its refusal.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from unittest import TestCase, mock
import multiprocessing
import os
import socket
import ssl

from floati.cross_authority import Capability
from floati.cross_journal import CrossJournal
from floati.errors import ProtocolRefusal
import tests.test_cross_lan as lan


_STAMP = "2026-11-25T00:00:00.000Z"


def _request(pair, *, verb="send", note="Installed peer witness", recipient="peer"):
    return {"verb": verb, "envelope_fields": {
        "v": 5, "kind": "ask_question" if verb == "ask" else "message", "message_class": "normal",
        "pair_id": pair, "direction": "T-to-S", "sender_node": "local", "recipient_node": recipient,
        "reply_to": None, "repo": None, "sha": None, "doc": None, "note": note,
    }}


def _lan_request(pair):
    """The exact request the LAN fixture authority allocated under key `first`."""
    return {"verb": "send", "envelope_fields": {
        "v": 5, "kind": "message", "message_class": "normal", "pair_id": lan._PAIR,
        "direction": pair.outbound, "sender_node": "sender", "recipient_node": "peer",
        "reply_to": None, "repo": None, "sha": None, "doc": None, "note": "local request",
    }}


class _BackendMaterial:
    """The pairing owner's seam, supplied by the fixture pair backend."""

    def __init__(self, backend):
        self.backend = backend

    def material(self, owner, record):
        from floati.cross_lan import TlsIdentity

        self.backend.effects.require_record(owner.journal_id, record)
        files = self.backend.material
        local = ssl.PEM_cert_to_DER_cert(files.leaf.read_text())
        return files.item.gate_root, TlsIdentity(files.leaf, files.key, local, bytes.fromhex(record["peer_der"]))

    def prove(self, record, *, phase):
        return self.backend.prove_pair_material(record, phase=phase)


class _GateMaterial:
    """The same seam for a LAN fixture pair."""

    def __init__(self, pair):
        self.pair = pair

    def material(self, owner, record):
        return self.pair.root, self.pair.identity

    def prove(self, record, *, phase):
        return record["peer_der"] == self.pair.identity.peer_der.hex() and record["role"] == self.pair.role


def _backend_peer(backend, *, ssh_runtime=None, material=None):
    """A fresh installed composition over a paired root: a restart is a new call."""
    from floati.cross_installed import observe_stdio
    from floati.cross_optin import _journal
    from floati.cross_peer import InstalledPeer

    effects = backend.inventory.effects
    effects.verify_endpoint = lambda record, owner: observe_stdio(record) if owner is effects else "pending"

    def open_journal(**providers):
        return _journal(backend.root, backend.store, effects, approve=lambda phase, body: False, **providers)[0]

    return InstalledPeer(open_journal, effects, material or _BackendMaterial(backend),
                         senders=lambda: {"local"}, ssh_runtime=ssh_runtime)


def _serve_one(build, server, client, report, reply):
    client.close()
    report.close()
    try:
        peer = build()
        session = peer.start_stdio().accept(server, monotonic() + 20)
        reply.send(None if session is None else peer.serve_ingress(session))
    except ProtocolRefusal as refusal:
        reply.send(("refused", refusal.code))
    except BaseException as exc:
        reply.send(repr(exc))
    finally:
        reply.close()
        server.close()


class _ForkedEndpoints:
    """The SSH runtime double: each connection starts one fresh receiver process."""

    def __init__(self, build):
        self.build, self.children = build, []

    def open(self, target, *, bootstrap):
        context = multiprocessing.get_context("fork")
        client, server = socket.socketpair()
        report, reply = context.Pipe(duplex=False)
        child = context.Process(target=_serve_one, args=(self.build, server, client, report, reply))
        child.start()
        server.close()
        reply.close()
        self.children.append((child, report))
        return SimpleNamespace(stream=client, close=client.close,
                               outcome=lambda deadline: SimpleNamespace(exit_status=0))

    def collect(self):
        statuses = []
        for child, report in self.children:
            child.join(timeout=30)
            statuses.append(report.recv() if child.exitcode == 0 and report.poll(1) else f"exit {child.exitcode}")
            report.close()
        self.children = []
        return statuses


class InstalledPeerTests(TestCase):
    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp
    _attended_session_pair = lan.CrossLanTests._attended_session_pair

    def _roots(self, *, allow=("peer",)):
        """Two paired roots over the SSH route, or None after proving the runtime refusal."""
        case = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(case.cleanup)
        pair = self._attended_session_pair(Path(case.name), allow=allow)
        if pair is None:
            return None
        show, join = pair
        return show.backend, join.backend, join.active["pair_id"]

    @contextmanager
    def _cut(self, kind):
        from floati.cross_lan import LanSession
        from floati.framing import decode_frames

        if kind is None:
            yield
            return
        original = LanSession._send_frame

        def send(session, payload, until):
            frame, = decode_frames(payload + b"\n")
            if frame.get("t") == kind:
                session.close()
                raise EOFError
            original(session, payload, until)

        with mock.patch.object(LanSession, "_send_frame", send):
            yield

    def _send(self, roots, caller, key, request, *, cut=None):
        receiver, sender, _ = roots
        endpoints = _ForkedEndpoints(lambda: _backend_peer(receiver))
        self.addCleanup(endpoints.collect)
        with self._cut(cut):
            status = _backend_peer(sender, ssh_runtime=endpoints).send(
                caller, key, request, deadline=monotonic() + 30, timestamp=_STAMP)
            served = endpoints.collect()
        for item in served:
            self.assertNotIsInstance(item, (str, tuple), item)
        return status, served

    def _send_refused(self, roots, caller, key, request):
        """The same exchange, where the receiver process is expected to refuse at its start."""
        receiver, sender, _ = roots
        endpoints = _ForkedEndpoints(lambda: _backend_peer(receiver))
        self.addCleanup(endpoints.collect)
        status = _backend_peer(sender, ssh_runtime=endpoints).send(
            caller, key, request, deadline=monotonic() + 30, timestamp=_STAMP)
        return status, endpoints.collect()

    @staticmethod
    def _rows(backend):
        return _backend_peer(backend).journal.read_committed(require_settled=True).records

    def _inbound(self, backend):
        return [row for row in self._rows(backend) if row["kind"] == "remote_inbound"]

    def test_installed_peers_settle_same_ask_receipts_after_lost_receipt_and_lost_ack(self):
        expected = {None: ("received_confirmed", "delivered_remote"),
                    "receipt": ("UNKNOWN", "UNKNOWN"),
                    "receipt_ack": ("UNKNOWN", "delivered_remote")}
        for cut, first in expected.items():
            with self.subTest(cut=cut):
                roots = self._roots()
                if roots is None:
                    return
                receiver, sender, pair = roots
                caller = Capability("L", pair, verb="ask")
                request = _request(pair, verb="ask", note="What is the current result?")
                status, _ = self._send(roots, caller, "same-ask", request, cut=cut)
                inbound, = self._inbound(receiver)
                # Durable readback in fresh processes, never the connection's own view.
                readback = (_backend_peer(receiver).receipt(inbound["id"]).outcome,
                            _backend_peer(sender).receipt(status.record_id).outcome)
                self.assertEqual(first, readback)
                self.assertEqual(first[1], status.outcome)

                retry, _ = self._send(roots, caller, "same-ask", request)
                self.assertEqual((status.record_id, "delivered_remote"), (retry.record_id, retry.outcome))
                self.assertEqual(("received_confirmed", "delivered_remote"),
                                 (_backend_peer(receiver).receipt(inbound["id"]).outcome,
                                  _backend_peer(sender).receipt(status.record_id).outcome))
                inbound, = self._inbound(receiver)
                witness, = [row for row in self._rows(sender) if row["kind"] == "remote_peer_receipt"]
                self.assertEqual((inbound["receipt_id"], inbound["receipt_body"], inbound["receipt_digest"]),
                                 (witness["receipt_id"], witness["receipt_body"], witness["receipt_digest"]))
                self.assertEqual(inbound["receipt_id"], retry.receipt_id)

    def test_installed_sender_completes_every_reconciliation_page_in_one_ask(self):
        roots = self._roots()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        first, _ = self._send(roots, caller, "1", _request(pair, note="witness 1"))
        self.assertEqual("delivered_remote", first.outcome)
        peer = _backend_peer(sender)
        for number in range(2, 258):
            allocated = peer.journal.allocate_outbound(caller, str(number), _request(pair, note=f"witness {number}"),
                                                       _STAMP)
            self.assertEqual("committed", allocated.status)
        # A summary that does not fit the receiver's history: the whole scan runs, inside one ask.
        from floati import cross_session

        summary = cross_session._summary
        with mock.patch.object(cross_session, "_summary", lambda header, pages: dict(summary(header, pages), count=2)):
            status, served = self._send(roots, caller, "257", _request(pair, note="witness 257"))
        self.assertEqual("delivered_remote", status.outcome)
        # One connection per page: the first page continues, the final page carries the envelope.
        self.assertEqual(["closed", "closed"], [item.outcome for item in served])
        self.assertEqual([1, 257], [row["delivery_seq"] for row in self._inbound(receiver)])
        witness = next(row for row in self._rows(sender)
                       if row["kind"] == "remote_peer_receipt" and row["delivery_seq"] == 257)
        self.assertEqual(witness["receipt_digest"], self._inbound(receiver)[-1]["receipt_digest"])

    def test_installed_consumer_refuses_a_restored_history_without_republishing(self):
        roots = self._roots()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        self.assertEqual("delivered_remote", self._send(roots, caller, "1", _request(pair, note="one"))[0].outcome)
        directory = receiver.root.tenant_home / "cross"
        saved = {entry.name: Path(entry.path).read_bytes() for entry in os.scandir(directory) if entry.is_file()}
        second, _ = self._send(roots, caller, "2", _request(pair, note="two"))
        self.assertEqual("delivered_remote", second.outcome)
        # Restore the receiver's state before its consumer restarts.
        for entry in os.scandir(directory):
            if entry.is_file() and entry.name not in saved:
                os.unlink(entry.path)
        for name, payload in saved.items():
            (directory / name).write_bytes(payload)
        before = sorted((entry.name, Path(entry.path).read_bytes()) for entry in os.scandir(directory)
                        if entry.is_file() and entry.name != "journal.lock")
        for attempt in ("first", "retry"):
            with self.subTest(attempt=attempt):
                third, served = self._send_refused(roots, caller, "3", _request(pair, note="three"))
                # The restarted consumer measures its own enable inventory against the restored
                # history and refuses at its start, before it reads a byte from the peer. The
                # dialler reads that as a silent close and retries exactly once.
                self.assertEqual([("refused", "cross_enable_inventory_unproved")] * 2, served)
                self.assertEqual(("UNKNOWN", "cross_peer_silent_close"), (third.outcome, third.code))
                self.assertEqual("UNKNOWN", _backend_peer(sender).receipt(third.record_id).outcome)
        after = sorted((entry.name, Path(entry.path).read_bytes()) for entry in os.scandir(directory)
                       if entry.is_file() and entry.name != "journal.lock")
        self.assertEqual(before, after)
        self.assertEqual([1], [row["delivery_seq"] for row in self._inbound(receiver)])
        self.assertEqual("delivered_remote", _backend_peer(sender).receipt(second.record_id).outcome)

    def test_installed_prune_retains_the_exact_outcome_of_a_retried_ask(self):
        roots = self._roots(allow=())
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        request = _request(pair, note="one")
        initial, _ = self._send(roots, caller, "1", request)
        self.assertEqual("refused_remote", initial.outcome)
        self.assertEqual(1, _backend_peer(receiver).prune_receiver(pair, "T-to-S", 1)["frontier"])
        self.assertEqual("refused_remote", self._send(roots, caller, "2", _request(pair, note="two"))[0].outcome)
        self.assertEqual(1, _backend_peer(sender).prune_sender(pair, "T-to-S", 1)["floor"])
        retry, served = self._send(roots, caller, "1", request)
        # A retired item resolves from its replay; it is never dialled again.
        self.assertEqual([], served)
        self.assertEqual(initial, retry)
        self.assertEqual(initial, _backend_peer(sender).receipt(initial.record_id))
        self.assertEqual([2], [row["delivery_seq"] for row in self._inbound(receiver)])

    def test_installed_consumer_charges_the_pair_rate_across_restarted_receivers(self):
        from datetime import datetime, timezone
        from floati import cross_session

        roots = self._roots(allow=())
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")

        class FixedClock(datetime):
            seconds = 0

            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 28, second=cls.seconds, tzinfo=timezone.utc)

        with mock.patch.object(cross_session, "datetime", FixedClock):
            # Every ask reaches a freshly started receiver process.
            statuses = [self._send(roots, caller, str(n), _request(pair, note=f"rate {n}"))[0] for n in range(1, 12)]
            self.assertEqual(["refused_remote"] * 10, [status.outcome for status in statuses[:10]])
            self.assertEqual(("transient_refused", "cross_rate_limited"), (statuses[-1].outcome, statuses[-1].code))
            self.assertEqual(10, _backend_peer(receiver).prune_receiver(pair, "T-to-S", 10)["frontier"])
            retry = self._send(roots, caller, "11", _request(pair, note="rate 11"))[0]
            self.assertEqual(("transient_refused", "cross_rate_limited"), (retry.outcome, retry.code))
            FixedClock.seconds = 2
            self.assertEqual("refused_remote",
                             self._send(roots, caller, "11", _request(pair, note="rate 11"))[0].outcome)
        self.assertEqual([11], [row["delivery_seq"] for row in self._inbound(receiver)])

    def test_installed_consumer_refuses_an_envelope_beyond_the_gap_budget(self):
        from floati.cross_coordinates import digest, enc, envelope_id
        from floati.framing import decode_frames, encode_frame

        roots = self._roots()
        if roots is None:
            return
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        request = _request(pair, note="gap")
        first = _backend_peer(sender).journal.allocate_outbound(caller, "1", request, _STAMP).record_id
        endpoints = _ForkedEndpoints(lambda: _backend_peer(receiver))
        self.addCleanup(endpoints.collect)
        peer = _backend_peer(sender, ssh_runtime=endpoints)
        outbound = next(row for row in peer.journal.read_committed().records if row["id"] == first)
        deadline = monotonic() + 30
        # An authenticated peer that skips past the open-gap budget.
        with peer.transport.dial(caller, first, "local", deadline) as session:
            def send(frame):
                session._send_frame(encode_frame(frame)[:-1], deadline)

            def read():
                while True:
                    frame, = decode_frames(session._receive_frame(deadline) + b"\n")
                    # The endpoint also reconciles its own direction (R6.7, NET-LAN-1b-iii); this
                    # hand-driven dialler leaves that inventory unanswered, as a peer may.
                    if (frame.get("t"), frame.get("phase")) not in (("reconcile", "inventory"), ("reconcile", "summary")):
                        return frame

            sequence = 1026
            envelope = dict(outbound["envelope"], seq=sequence, envelope_id=envelope_id(pair, "T-to-S", sequence))
            witness = digest(enc(b"floati-remote-envelope-v5"), enc(encode_frame(envelope)[:-1]))
            header = dict(pair_id=pair, direction="T-to-S", frontier=0, checkpoint_digest=None)
            page = dict(page=0, last=True, receipted=[], outstanding=[[sequence, witness]])
            start = digest(enc(b"floati-reconcile-start-v6"), enc(encode_frame(header)[:-1]))
            scan = digest(enc(b"floati-reconcile-page-v6"), enc(bytes.fromhex(start)), enc(encode_frame(page)[:-1]))
            send(dict(t="hello", v=7, pair_id=pair, role="T"))
            send(dict(t="reconcile", phase="inventory", scan_id=scan, **header, **page))
            self.assertEqual("checked", read()["phase"])
            send(dict(t="envelope", envelope=envelope, envelope_digest=witness))
            response = read()
            send({"t": "bye"})
        self.assertEqual(["closed"], [item.outcome for item in endpoints.collect()])
        self.assertEqual(("refusal", "cross_rate_limited", sequence),
                         (response.get("t"), response.get("code"), response.get("seq")))
        self.assertEqual([], self._inbound(receiver))
        self.assertEqual("delivered_remote", self._send(roots, caller, "1", request)[0].outcome)
        self.assertEqual([1], [row["delivery_seq"] for row in self._inbound(receiver)])

    def _lan_peer(self, role, index, target=None):
        from floati.cross_lan import GatePair, TlsIdentity
        from floati.cross_peer import InstalledPeer

        cert, key, local = self.leaves[role]
        peer_der = self.leaves["T" if role == "S" else "S"][2]
        pair = GatePair(lan._OWNER, role, lan._ROOT, TlsIdentity(cert, key, local, peer_der), target, 0, 1)
        directory = Path(self.root.name) / f"lan-{role}-{index}"
        owner = lan._Authority(directory, pair)

        def open_journal(**providers):
            return CrossJournal(directory, storage=owner.storage, anchor_store=owner.journal._anchor_store,
                                enable_inventory=lan._OwnedEnableInventory(),
                                enable_approval=lambda phase, body: False, **providers)

        peer = InstalledPeer(open_journal, SimpleNamespace(), _GateMaterial(owner.pair), senders=lambda: {"sender"})
        return owner, peer

    def _lan_listener(self, index=0):
        from floati.cross_lan import LanAddress

        owner, peer = self._lan_peer("S", index)
        listener = peer.transport.listen(LanAddress("127.0.0.1", 0))
        self.addCleanup(listener.close)
        return owner, peer, listener

    def test_installed_listener_and_dialler_hold_their_tls_roles_with_two_sided_receipts(self):
        from hashlib import sha256
        from floati.cross_lan import LanAddress, LanTransport

        if not lan._has_tls13_runtime():
            owner, peer = self._lan_peer("S", 0)
            with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
                with self.assertRaises(ProtocolRefusal) as refused:
                    peer.transport.listen(LanAddress("127.0.0.1", 0))
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            return
        server, listener_peer, listener = self._lan_listener()
        client, dialler_peer = self._lan_peer("T", 1, listener.address)
        evidence = {}
        dial = LanTransport.dial

        def spy(transport, *args):
            session = dial(transport, *args)
            evidence["dialler"] = session.tls
            return session

        def serve():
            session = listener.accept(monotonic() + 10)
            if session is None:
                return None
            evidence["listener"] = session.tls
            return listener_peer.serve_ingress(session)

        with ThreadPoolExecutor(max_workers=1) as pool, mock.patch.object(LanTransport, "dial", spy):
            served = pool.submit(serve)
            status = dialler_peer.send(lan._SEND, "first", _lan_request(client.pair), deadline=monotonic() + 10,
                                       timestamp=_STAMP)
            self.assertEqual("closed", served.result(timeout=10).outcome)
        self.assertEqual("refused_remote", status.outcome)
        self.assertEqual({"listener": "TLSv1.3", "dialler": "TLSv1.3"},
                         {side: tls.version for side, tls in evidence.items()})
        for owner, side, peer_leaf in ((server, "listener", self.leaves["T"][2]),
                                       (client, "dialler", self.leaves["S"][2])):
            rows = owner.journal.read_committed(require_settled=True).records
            opened, = [row for row in rows if row["kind"] == "remote_session_opened"]
            self.assertEqual((side, sha256(peer_leaf).hexdigest()), (opened["local_side"], opened["peer_der_sha256"]))
        registered, = [row for row in server.journal.read_committed(require_settled=True).records
                       if row["kind"] == "remote_endpoint_registered"]
        self.assertEqual(({"host": "127.0.0.1", "port": 0}, listener.address.port, os.getpid()),
                         (registered["approved"], registered["bound"]["port"], registered["pid"]))
        # The authority vouches only for the exact binding it registered in this process.
        self.assertEqual("bound", listener_peer.authority.observe(registered))
        self.assertEqual("pending", listener_peer.authority.observe(dict(registered, socket_token="0" * 32)))
        self.assertEqual("pending", dialler_peer.authority.observe(registered))
        inbound, = [row for row in server.journal.read_committed(require_settled=True).records
                    if row["kind"] == "remote_inbound"]
        witness, = [row for row in client.journal.read_committed(require_settled=True).records
                    if row["kind"] == "remote_peer_receipt"]
        self.assertEqual((inbound["receipt_body"], inbound["receipt_digest"]),
                         (witness["receipt_body"], witness["receipt_digest"]))
        self.assertEqual("refused_remote_confirmed", listener_peer.receipt(inbound["id"]).outcome)

    def test_installed_listener_reveals_nothing_before_the_gate_and_never_resumes(self):
        from floati.cross_lan import LanAddress
        from floati.cross_pair_codes import direction_key, gate_prefix

        if not lan._has_tls13_runtime():
            owner, peer = self._lan_peer("S", 0)
            with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
                with self.assertRaises(ProtocolRefusal) as refused:
                    peer.transport.listen(LanAddress("127.0.0.1", 0))
            self.assertEqual("cross_runtime_unsupported", refused.exception.code)
            return
        server, _, listener = self._lan_listener()
        before = server.storage.read("gate-state")
        key = direction_key(lan._ROOT, bytes.fromhex(lan._PAIR), "T-to-S")
        valid = gate_prefix(key, 1)
        probes = {
            "EOF": b"", "short": valid[:63], "unknown key": gate_prefix(b"\xff" * 32, 1),
            "wrong version": b"\x02" + valid[1:], "reserved": valid[:1] + b"\x01" + valid[2:],
            "overflow": valid[:24] + (1 << 53).to_bytes(8, "big") + valid[32:],
        }

        def opens():
            return [row for row in server.journal.read_committed(require_settled=True).records
                    if row["kind"] == "remote_session_opened"]

        with ThreadPoolExecutor(max_workers=1) as pool:
            for label, probe in probes.items():
                with self.subTest(label=label):
                    future = pool.submit(listener.accept, monotonic() + 4)
                    with socket.create_connection((listener.address.host, listener.address.port), timeout=4) as raw:
                        raw.sendall(probe)
                        raw.shutdown(socket.SHUT_WR)
                        self.assertEqual(b"", raw.recv(4096))
                    self.assertIsNone(future.result(timeout=4))
            self.assertEqual(before, server.storage.read("gate-state"))
            self.assertEqual([], opens())

            cert, private, _ = self.leaves["T"]
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
            context.check_hostname = False
            context.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(self.leaves["S"][2]))
            context.load_cert_chain(cert, private)
            prior, seen = None, []
            for counter in (1, 2):
                future = pool.submit(listener.accept, monotonic() + 10)
                with socket.create_connection((listener.address.host, listener.address.port), timeout=4) as raw:
                    raw.sendall(gate_prefix(key, counter))
                    with context.wrap_socket(raw, session=prior) as client:
                        session = future.result(timeout=10)
                        self.assertIsNotNone(session)
                        # Read once so a NewSessionTicket the listener sent would be processed.
                        client.settimeout(1)
                        with self.assertRaises((socket.timeout, TimeoutError)):
                            client.recv(1)
                        session.close()
                        seen.append((client.version(), client.session_reused,
                                     getattr(client.session, "has_ticket", False)))
                        prior = client.session
        # The listener issues no ticket, so the second client has nothing to resume.
        self.assertEqual([("TLSv1.3", False, False)] * 2, seen)
        self.assertEqual([1, 2], [row["gate_counter"] for row in opens()])

    def test_installed_traffic_refuses_closed_before_qualification(self):
        from floati import cross_optin, cross_peer
        from floati.cross_lan import JournalLanAuthority, LanAddress, LanSession
        from floati.cross_peer import RefusingPairMaterial
        from floati.cross_session import serve_ingress
        from floati.root import FloatiRoot

        # The installed command composes traffic only after the store is admitted.
        root = FloatiRoot.open_direct_home(Path(self.root.name) / "fleet", create=True)
        unavailable = ProtocolRefusal("cross_key_store_unavailable", "fixture: no key store")
        with mock.patch.object(cross_optin, "_installed_destination", return_value=Path(self.root.name)),\
                mock.patch.object(cross_optin, "configured_root", return_value=(root, b"config")),\
                mock.patch.object(cross_optin, "open_backend", side_effect=unavailable),\
                mock.patch.object(cross_peer, "InstalledPeer", side_effect=AssertionError("composed before admission")):
            with self.assertRaises(ProtocolRefusal) as refused:
                cross_optin._installed_services()
        self.assertEqual("cross_key_store_unavailable", refused.exception.code)

        # A stream whose owner is not a root journal never reaches the consumer.
        for owner in (object(), JournalLanAuthority(object(), lambda: "token")):
            with self.subTest(owner=type(owner).__name__):
                session = LanSession(SimpleNamespace(_authority=owner), None, SimpleNamespace(evidence=None))
                with self.assertRaises(ProtocolRefusal) as refused:
                    serve_ingress(session)
                self.assertEqual("cross_stream_owner_invalid", refused.exception.code)

        if not lan._has_tls13_runtime():
            return
        # A bind outside the settled plan refuses before any socket.
        _, server = self._lan_peer("S", 0)
        with mock.patch("socket.socket", side_effect=AssertionError("socket allocated")):
            with self.assertRaises(ProtocolRefusal) as refused:
                server.transport.listen(LanAddress("127.0.0.1", 9))
        self.assertEqual("cross_lan_bind_unapproved", refused.exception.code)

        # Until pairing supplies material, the installed default refuses traffic before any carrier.
        roots = self._roots()
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        carrier = SimpleNamespace(open=mock.Mock(side_effect=AssertionError("carrier opened")))
        with self.assertRaises(ProtocolRefusal) as refused:
            _backend_peer(sender, ssh_runtime=carrier, material=RefusingPairMaterial()).send(
                caller, "1", _request(pair), deadline=monotonic() + 10, timestamp=_STAMP)
        self.assertEqual("cross_pairing_material_unknown", refused.exception.code)
        carrier.open.assert_not_called()
        self.assertFalse(any(row["kind"] == "remote_outbound" for row in self._rows(sender)))
        client, server_socket = socket.socketpair()
        with client, server_socket:
            client.sendall(b"\x03" * 64)
            endpoint = _backend_peer(receiver, material=RefusingPairMaterial()).start_stdio()
            with self.assertRaises(ProtocolRefusal):
                endpoint.accept(server_socket, monotonic() + 5)
            server_socket.setblocking(False)
            self.assertEqual(64, len(server_socket.recv(128)))


class _ClearStream:
    """A cleartext stand-in for TlsStream, below TLS on purpose.

    It exchanges the pinned leaves and carries frames, so the session, peer,
    delivery and journal logic above TLS runs on an interpreter without TLS 1.3.
    It qualifies nothing cryptographic; the TLS tests above own that.
    """

    evidence = "cleartext fixture"

    def __init__(self, raw, identity, *, server, deadline):
        from floati.cross_lan_tls import SilentClose, raw_send, read_exact

        self.raw = raw
        raw_send(raw, len(identity.local_der).to_bytes(2, "big") + identity.local_der, deadline)
        first = self.receive(1, deadline)
        if not first and not server:
            raise SilentClose
        if not first:
            raise EOFError
        size = int.from_bytes(first + read_exact(self.receive, 1, deadline), "big")
        self.peer = read_exact(self.receive, size, deadline)
        if self.peer != identity.peer_der:
            raise ProtocolRefusal("cross_pin_mismatch", "The fixture leaf differs from the paired leaf.")

    def peer_der(self):
        return self.peer

    def send(self, data, deadline):
        from floati.cross_lan_tls import raw_send

        raw_send(self.raw, data, deadline)

    def receive(self, size, deadline):
        from floati.cross_lan_tls import raw_receive

        return raw_receive(self.raw, size, deadline)


class ClearStreamBoundaryTests(TestCase):
    def test_only_pre_handshake_dial_eof_is_silent(self):
        from floati.cross_lan_tls import SilentClose

        identity = SimpleNamespace(local_der=b"x", peer_der=b"xy")
        for server in (False, True):
            for prefix in (b"", b"\x00", b"\x00\x02", b"\x00\x02x"):
                with self.subTest(server=server, prefix=prefix):
                    raw = mock.Mock()
                    raw.recv.side_effect = [bytes([c]) for c in prefix] + [b""]
                    with self.assertRaises(EOFError) as error:
                        _ClearStream(raw, identity, server=server, deadline=monotonic() + 1)
                    self.assertIs(type(error.exception), SilentClose if not server and not prefix else EOFError)


class _ClearMaterial:
    """The pairing seam for a fixture pair whose ceremony ran without TLS."""

    def __init__(self, backend, leaves):
        self.backend, self.leaves = backend, leaves

    def material(self, owner, record):
        from floati.cross_lan import TlsIdentity

        self.backend.effects.require_record(owner.journal_id, record)
        cert, key, local = self.leaves[self.backend.role]
        return self.backend.material.item.gate_root, TlsIdentity(cert, key, local, bytes.fromhex(record["peer_der"]))

    def prove(self, record, *, phase):
        return self.backend.prove_pair_material(record, phase=phase)


def _clear_peer(backend, leaves, *, ssh_runtime=None):
    """The installed composition over a fixture pair, with a runtime that needs no TLS."""
    from floati.cross_installed import observe_stdio
    from floati.cross_peer import InstalledPeer

    effects = SimpleNamespace()
    effects.verify_endpoint = lambda record, owner: observe_stdio(record) if owner is effects else "pending"

    def open_journal(**providers):
        return CrossJournal(backend.directory, anchor_store=backend.anchor, enable_inventory=backend.inventory,
                            enable_approval=lambda phase, row: row == backend.start,
                            utc_day=lambda: "2026-01-01", **providers)

    return InstalledPeer(open_journal, effects, _ClearMaterial(backend, leaves), senders=lambda: {"local"},
                         runtime=SimpleNamespace(require=lambda: None), ssh_runtime=ssh_runtime)


class InstalledPeerClearTests(TestCase):
    """The same installed logic without a TLS runtime, so every interpreter sees it."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    _cut = InstalledPeerTests._cut

    def setUp(self):
        lan.CrossLanTests.setUp(self)
        # Inherited by every forked receiver, as the patch is applied before the fork.
        patcher = mock.patch("floati.cross_lan.TlsStream", _ClearStream)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _roots(self, *, allow=("peer",)):
        from tests.cross_pair_fixtures import _run_pair

        case = TemporaryDirectory(dir=self.root.name)
        self.addCleanup(case.cleanup)
        show, join = _run_pair(Path(case.name), "transport", None, (allow, ()), self.leaves)
        self.assertEqual(show.active["pair_id"], join.active["pair_id"])
        return show.backend, join.backend, join.active["pair_id"]

    def _peer(self, backend, **options):
        return _clear_peer(backend, self.leaves, **options)

    def _send(self, roots, caller, key, request, *, cut=None):
        receiver, sender, _ = roots
        endpoints = _ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        with self._cut(cut):
            status = self._peer(sender, ssh_runtime=endpoints).send(
                caller, key, request, deadline=monotonic() + 30, timestamp=_STAMP)
            served = endpoints.collect()
        for item in served:
            self.assertNotIsInstance(item, (str, tuple), item)
        return status, served

    def _rows(self, backend):
        return self._peer(backend).journal.read_committed(require_settled=True).records

    def _inbound(self, backend):
        return [row for row in self._rows(backend) if row["kind"] == "remote_inbound"]

    def test_clear_retry_settles_a_lost_receipt_and_a_lost_ack_with_one_publication(self):
        expected = {"receipt": ("UNKNOWN", "UNKNOWN"), "receipt_ack": ("UNKNOWN", "delivered_remote")}
        for cut, first in expected.items():
            with self.subTest(cut=cut):
                roots = self._roots()
                receiver, sender, pair = roots
                caller = Capability("L", pair, verb="ask")
                request = _request(pair, verb="ask", note="What is the current result?")
                status, _ = self._send(roots, caller, "same-ask", request, cut=cut)
                inbound, = self._inbound(receiver)
                # A fresh read on each side: an unconfirmed receipt is never a delivery.
                self.assertEqual(first, (self._peer(receiver).receipt(inbound["id"]).outcome,
                                         self._peer(sender).receipt(status.record_id).outcome))
                self.assertEqual(first[1], status.outcome)

                retry, _ = self._send(roots, caller, "same-ask", request)
                # The same key names the same item, and the receiver answers from its first receipt.
                self.assertEqual((status.record_id, "delivered_remote"), (retry.record_id, retry.outcome))
                self.assertEqual(("received_confirmed", "delivered_remote"),
                                 (self._peer(receiver).receipt(inbound["id"]).outcome,
                                  self._peer(sender).receipt(status.record_id).outcome))
                inbound, = self._inbound(receiver)
                witness, = [row for row in self._rows(sender) if row["kind"] == "remote_peer_receipt"]
                self.assertEqual((inbound["receipt_id"], inbound["receipt_body"], inbound["receipt_digest"]),
                                 (witness["receipt_id"], witness["receipt_body"], witness["receipt_digest"]))
                self.assertEqual(inbound["receipt_id"], retry.receipt_id)

    def test_clear_consumer_refuses_an_envelope_beyond_the_gap_budget(self):
        from floati.cross_coordinates import digest, enc, envelope_id
        from floati.framing import decode_frames, encode_frame

        roots = self._roots()
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        request = _request(pair, note="gap")
        first = self._peer(sender).journal.allocate_outbound(caller, "1", request, _STAMP).record_id
        endpoints = _ForkedEndpoints(lambda: self._peer(receiver))
        self.addCleanup(endpoints.collect)
        peer = self._peer(sender, ssh_runtime=endpoints)
        outbound = next(row for row in peer.journal.read_committed().records if row["id"] == first)
        deadline = monotonic() + 30
        with peer.transport.dial(caller, first, "local", deadline) as session:
            def send(frame):
                session._send_frame(encode_frame(frame)[:-1], deadline)

            def read():
                while True:
                    frame, = decode_frames(session._receive_frame(deadline) + b"\n")
                    # The endpoint also reconciles its own direction (R6.7, NET-LAN-1b-iii); this
                    # hand-driven dialler leaves that inventory unanswered, as a peer may.
                    if (frame.get("t"), frame.get("phase")) not in (("reconcile", "inventory"), ("reconcile", "summary")):
                        return frame

            sequence = 1026
            envelope = dict(outbound["envelope"], seq=sequence, envelope_id=envelope_id(pair, "T-to-S", sequence))
            witness = digest(enc(b"floati-remote-envelope-v5"), enc(encode_frame(envelope)[:-1]))
            header = dict(pair_id=pair, direction="T-to-S", frontier=0, checkpoint_digest=None)
            page = dict(page=0, last=True, receipted=[], outstanding=[[sequence, witness]])
            start = digest(enc(b"floati-reconcile-start-v6"), enc(encode_frame(header)[:-1]))
            scan = digest(enc(b"floati-reconcile-page-v6"), enc(bytes.fromhex(start)), enc(encode_frame(page)[:-1]))
            send(dict(t="hello", v=7, pair_id=pair, role="T"))
            send(dict(t="reconcile", phase="inventory", scan_id=scan, **header, **page))
            self.assertEqual("checked", read()["phase"])
            send(dict(t="envelope", envelope=envelope, envelope_digest=witness))
            response = read()
            send({"t": "bye"})
        self.assertEqual(["closed"], [item.outcome for item in endpoints.collect()])
        self.assertEqual(("refusal", "cross_rate_limited", sequence),
                         (response.get("t"), response.get("code"), response.get("seq")))
        self.assertEqual([], self._inbound(receiver))
        self.assertEqual("delivered_remote", self._send(roots, caller, "1", request)[0].outcome)
        self.assertEqual([1], [row["delivery_seq"] for row in self._inbound(receiver)])

    def test_clear_retry_of_a_pruned_ask_never_reaches_the_transport(self):
        roots = self._roots(allow=())
        receiver, sender, pair = roots
        caller = Capability("L", pair, verb="send")
        request = _request(pair, note="one")
        initial, _ = self._send(roots, caller, "1", request)
        self.assertEqual("refused_remote", initial.outcome)
        self.assertEqual(1, self._peer(receiver).prune_receiver(pair, "T-to-S", 1)["frontier"])
        self.assertEqual("refused_remote", self._send(roots, caller, "2", _request(pair, note="two"))[0].outcome)
        self.assertEqual(1, self._peer(sender).prune_sender(pair, "T-to-S", 1)["floor"])
        before = self._rows(sender)
        peer = self._peer(sender)
        with mock.patch.object(peer.transport, "dial", side_effect=AssertionError("a retired ask reached the transport")):
            retry = peer.send(caller, "1", request, deadline=monotonic() + 30, timestamp=_STAMP)
        self.assertEqual(initial, retry)
        self.assertEqual(before, self._rows(sender))
        self.assertEqual([2], [row["delivery_seq"] for row in self._inbound(receiver)])

    def test_ingress_charge_spends_a_burst_of_ten_and_refills_one_token_per_two_seconds(self):
        from floati.cross_delivery import charge_ingress, ingress_budget

        now, budget = 1_000_000, None
        for _ in range(10):
            budget = charge_ingress(budget, now)
            self.assertIsNotNone(budget)
        self.assertEqual([now, 0], budget)
        self.assertIsNone(charge_ingress(budget, now))
        self.assertIsNone(charge_ingress(budget, now + 1_999))
        # A clock that steps back is not credit.
        self.assertIsNone(charge_ingress(budget, now - 60_000))
        self.assertEqual([now + 2_000, 0], charge_ingress(budget, now + 2_000))
        # The latest charge wins, and at one tick the lower remaining credit is the later one.
        rows = [{"pair_id": "p", "kind": "remote_inbound", "ingress_budget": [now, 4_000]},
                {"pair_id": "p", "kind": "remote_inbound", "ingress_budget": [now, 2_000]},
                {"pair_id": "q", "kind": "remote_inbound", "ingress_budget": [now + 9, 0]}]
        self.assertEqual([now, 2_000], ingress_budget(rows, "p"))
        self.assertIsNone(ingress_budget(rows, "r"))
