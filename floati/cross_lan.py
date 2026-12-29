"""Opt-in direct LAN transport. Discovery is limited to explicit destinations."""

from __future__ import annotations

import errno
import ipaddress
import os
import select
import socket
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from secrets import token_bytes, token_hex
from threading import BoundedSemaphore, Lock
from time import monotonic
from typing import ContextManager, Mapping, Protocol

from .cross_attended import endpoint_refusal
from .cross_authority import Capability
from .cross_coordinates import MAX_INTEGER
from .cross_dial import DIAL_FAILURES, DirectTarget, TransportGrant, missing_grant
from .cross_ssh import SshTarget
from .cross_gate import GateImage, GateOwner, replace_gate
from .cross_journal import AuthenticatedOpen, GateProjection, LocalDial, Storage
from .cross_lan_tls import (
    LanPairChannel as LanPairChannel, SilentClose, TlsIdentity as TlsIdentity,
    TlsRuntime as TlsRuntime, StdioStream, TlsStream, raw_receive, raw_send, read_exact, remaining,
)
from .cross_pair_codes import direction_key, gate_prefix
from .cross_pair_storage import require_gate_owner
from .errors import FloatiError, ProtocolRefusal
from .framing import decode_frames


_JUMP = 1 << 20
_MAX_FRAME = 256 * 1024
_PREFIX_SECONDS = 5  # From accept, for all 64 bytes together (design §3.4).
_CONNECT_SECONDS = 10  # For one TCP connect, as SSH's own ConnectTimeout (R12 Am5.3).


@dataclass(frozen=True)
class LanAddress:
    host: str
    port: int

    def __post_init__(self):
        if (not isinstance(self.host, str) or not self.host or self.host.startswith("-")
            or any(character.isspace() or ord(character) < 33 for character in self.host)
            or type(self.port) is not int or not 0 <= self.port <= 65535):
            raise ProtocolRefusal("cross_lan_address_invalid", "Choose an explicit LAN address and port.")


@dataclass(frozen=True)
class GatePair:
    owner: GateOwner
    role: str
    root: bytes = field(repr=False)
    identity: TlsIdentity
    target: LanAddress | None
    inbound_max: int
    outbound_min_next: int
    grant: TransportGrant | None = field(default=None, repr=False)
    inbound_key: bytes = field(init=False, repr=False)
    outbound_key: bytes = field(init=False, repr=False)

    def __post_init__(self):
        self.owner.fields()
        if self.role not in {"S", "T"} or not isinstance(self.root, bytes) or len(self.root) != 32:
            raise _gate_unproved()
        if (type(self.inbound_max) is not int or not 0 <= self.inbound_max <= MAX_INTEGER
            or type(self.outbound_min_next) is not int or not 1 <= self.outbound_min_next <= MAX_INTEGER):
            raise _gate_unproved()
        pair_id = bytes.fromhex(self.owner.pair_id)
        object.__setattr__(self, "inbound_key", direction_key(self.root, pair_id, self.inbound))
        object.__setattr__(self, "outbound_key", direction_key(self.root, pair_id, self.outbound))

    @property
    def outbound(self) -> str:
        return "S-to-T" if self.role == "S" else "T-to-S"

    @property
    def inbound(self) -> str:
        return "T-to-S" if self.role == "S" else "S-to-T"

@dataclass(frozen=True)
class GateState:
    """Settled root and active pair materials, projected under the cross lock.

    The authority checks the independent anchor, config, active pair, item and
    shutdown fence. Maxima come from live and carried journal evidence.
    """

    storage: Storage
    pairs: tuple[GatePair, ...]

    def image(self) -> GateImage:
        raw = self.storage.read("gate-state")
        if raw is None:
            raise _gate_unproved()
        image = GateImage.decode(raw)
        if len(self.pairs) > 64 or len({pair.owner.pair_id for pair in self.pairs}) != len(self.pairs):
            raise _gate_unproved()
        for pair in self.pairs:
            _, inbound, _ = require_gate_owner(image, pair.owner, pair.inbound)
            outbound, _, _ = require_gate_owner(image, pair.owner, pair.outbound)
            if inbound < pair.inbound_max or outbound < pair.outbound_min_next:
                raise _gate_unproved()
        return image


def _gate_unproved():
    return ProtocolRefusal("cross_gate_ownership_unproved", "The current LAN gate could not be verified.")


class LanAuthority(Protocol):
    """Local composition seam. Gate transactions share the journal's cross lock."""

    def gate_transaction(self) -> ContextManager[GateState]: ...
    def current_gate(self, *, existing_open: bool) -> GateState: ...
    def bind_allowed(self, address: LanAddress) -> bool: ...
    def register_listener(self, approved: LanAddress, bound: LanAddress) -> str: ...
    def listener_current(self, address: LanAddress, endpoint_id: str) -> bool: ...
    def begin_local_dial(self, capability: Capability, record_id: str, sender: str) -> LocalDial: ...
    def dial_current(self, dial: LocalDial) -> bool: ...
    def discard_local_dial(self, dial: LocalDial) -> None: ...
    def finish_local_dial(self, dial, code, diagnostic=None) -> str: ...
    def open_authenticated(self, proof: Mapping[str, object], stream: object,
                           *, dial: LocalDial | None = None) -> AuthenticatedOpen: ...
    def close_authenticated(self, opened: AuthenticatedOpen) -> None: ...


def _spelled(address: LanAddress) -> dict:
    return {"host": address.host, "port": address.port}


class JournalLanAuthority:
    """The installed LanAuthority: one process's hold on its root journal.

    Gate, dial and open calls reach the journal unchanged. Listener calls are
    restated in the journal's terms, and the journal reads each registration
    back through `observe`, which vouches only for a binding this object
    registered in this process. It opens no socket itself.
    """

    _START = Capability("I", verb="endpoint_start")

    def __init__(self, journal, start_token):
        self.journal = journal
        self._start_token = start_token
        self._bindings = {}
        self._listening = set()
        self._retired = set()

    def gate_transaction(self):
        return self.journal.gate_transaction()

    def current_gate(self, *, existing_open: bool):
        return self.journal.current_gate(existing_open=existing_open)

    def begin_local_dial(self, capability, record_id, sender):
        return self.journal.begin_local_dial(capability, record_id, sender)

    def dial_current(self, dial):
        return self.journal.dial_current(dial)

    def discard_local_dial(self, dial):
        self.journal.discard_local_dial(dial)

    def finish_local_dial(self, dial, code, diagnostic=None):
        return self.journal.finish_local_dial(dial, code, diagnostic)

    def open_authenticated(self, proof, stream, *, dial=None):
        return self.journal.open_authenticated(proof, stream, dial=dial)

    def close_authenticated(self, opened):
        self.journal.close_authenticated(opened)

    def bind_allowed(self, address: LanAddress) -> bool:
        return self.journal.bind_allowed(_spelled(address)) is True

    def register_listener(self, approved: LanAddress, bound: LanAddress) -> str:
        token = self._start_token()
        if not isinstance(token, str) or not token:
            raise endpoint_refusal()
        identifier = token_hex(16)
        record_id = "cross-endpoint-" + identifier
        binding = {"approved": _spelled(approved), "bound": _spelled(bound), "dual_stack": approved.host == "any",
                   "pid": os.getpid(), "start_token": token, "socket_token": token_hex(16)}
        # The journal reads the binding back before it publishes it.
        self._bindings[record_id] = (approved, binding)
        try:
            result = self.journal.register_listener(self._START, identifier, binding, owner=self)
            if result.status != "committed" or result.record_id != record_id:
                raise endpoint_refusal()
        except BaseException:
            del self._bindings[record_id]
            raise
        return record_id

    def listener_current(self, address: LanAddress, endpoint_id: str) -> bool:
        entry = self._bindings.get(endpoint_id)
        return (entry is not None and entry[0] == address
                and self.journal.listener_current(endpoint_id[len("cross-endpoint-"):], entry[1], owner=self) is True)

    def mark_listening(self, endpoint_id: str) -> None:
        """The owner calls this once its socket listens."""
        if endpoint_id in self._bindings:
            self._listening.add(endpoint_id)

    def retire(self, endpoint_id: str) -> None:
        """The owner calls this after it closed the socket."""
        if endpoint_id in self._bindings:
            self._listening.discard(endpoint_id)
            self._retired.add(endpoint_id)

    def observe(self, record) -> str:
        endpoint_id = record.get("id")
        entry = self._bindings.get(endpoint_id)
        if entry is None or any(record.get(key) != value for key, value in entry[1].items()):
            return "pending"
        if endpoint_id in self._retired:
            return "inert"
        return "listening" if endpoint_id in self._listening else "bound"


def dial_target(pair: GatePair) -> LanAddress | SshTarget:
    grant = pair.grant
    if not isinstance(grant, TransportGrant) or not grant.matches(pair):
        raise missing_grant()
    if grant.name == "ssh" and isinstance(grant.target, SshTarget):
        return grant.target
    if grant.name == "direct" and isinstance(grant.target, DirectTarget):
        host = grant.target.host
        return LanAddress(host[1:-1] if host.startswith("[") else host, grant.target.port)
    raise missing_grant()


def _tcp_address(address: LanAddress):
    family, _, _, _, target = socket.getaddrinfo(address.host, address.port, type=socket.SOCK_STREAM,
                                                 proto=socket.IPPROTO_TCP)[0]
    ip = ipaddress.ip_address(target[0])
    mapped = getattr(ip, "ipv4_mapped", None)
    if ip.is_unspecified or (mapped is not None and mapped.is_unspecified):
        raise ProtocolRefusal("cross_lan_address_invalid", "Choose an explicit LAN address and port.")
    return family, target


@dataclass(frozen=True, eq=False)
class _GateEvent:
    pair: GatePair
    side: str
    counter: int
    owner_id: str
    listener: LanListener | None = None

    @property
    def direction(self) -> str:
        return self.pair.inbound if self.side == "listener" else self.pair.outbound


@dataclass
class _Live:
    raw: socket.socket
    event: _GateEvent
    body: dict
    published: bool = False


class LanTransport:
    """One local lifecycle owner for a cross root. Construction opens no sockets."""

    def __init__(self, authority: LanAuthority, runtime: TlsRuntime, *, ssh_runtime=None, pair_material=None):
        self._authority, self._runtime = authority, runtime
        self._ssh_runtime = ssh_runtime
        self._pair_material = pair_material
        self._dummy = tuple(token_bytes(32) for _ in range(64))
        self._pending_by_address = {}
        self._pending_lock = Lock()
        self._unauthenticated = BoundedSemaphore(16)
        self._authenticated = BoundedSemaphore(8)
        self._live: dict[TlsStream, _Live] = {}
        self._carriers = {}
        self._guard = Lock()

    def _gate_state(self, view):
        if isinstance(view, GateState):
            return view
        if not isinstance(view, GateProjection) or self._pair_material is None:
            raise _gate_unproved()
        pairs = []
        for entry in view.pairs:
            grant = TransportGrant.from_activation(entry.activation)
            root, identity = self._pair_material(entry.owner, entry.activation)
            if (not isinstance(identity, TlsIdentity)
                or sha256(identity.local_der).hexdigest() != entry.activation["local_der_sha256"]
                or not compare_digest(identity.peer_der.hex(), entry.activation["peer_der"])):
                raise _gate_unproved()
            outbound = "S-to-T" if grant.role == "S" else "T-to-S"
            inbound = "T-to-S" if grant.role == "S" else "S-to-T"
            pairs.append(GatePair(entry.owner, grant.role, root, identity, None,
                                  entry.counters[inbound].max_session,
                                  entry.counters[outbound].outbound_min_next, grant))
        return GateState(view.storage, tuple(pairs))

    @contextmanager
    def _gate_transaction(self):
        with self._authority.gate_transaction() as view:
            yield self._gate_state(view)

    def listen(self, address: LanAddress) -> LanListener:
        self._runtime.require()
        with self._gate_transaction() as gate:
            gate.image()
            self._require_bind(address)
        if address.host == "any":
            family, target = socket.AF_INET6, ("::", address.port)
        else:
            family, target = _tcp_address(address)
        with self._gate_transaction() as gate:
            gate.image()
            self._require_bind(address)
            stream = socket.socket(family, socket.SOCK_STREAM)
            try:
                if address.host == "any":
                    stream.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                if sys.platform == "linux":
                    # After a crash its closed connections hold the port for about a minute. Linux still refuses this
                    # option over any live listener on an overlapping address. macOS would let one specific address bind
                    # over a live wildcard listener, so it is not set there.
                    stream.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                stream.bind(target)
            except BaseException:
                stream.close()
                raise
        try:
            bound = _bound_address(stream)
            endpoint = self._authority.register_listener(address, bound)
            listener = LanListener(self, stream, address, endpoint, bound)
            with self._gate_transaction() as gate:
                gate.image()
                if listener.current() is not True:
                    raise _gate_unproved()
                stream.listen(16)
                stream.setblocking(False)
            return listener
        except BaseException:
            stream.close()
            raise

    def _require_bind(self, address):
        if self._authority.bind_allowed(address) is not True:
            raise ProtocolRefusal("cross_lan_bind_unapproved", "Approve the exact LAN listener address first.")

    def _accept(self, listener: LanListener, raw: socket.socket, stream_id: str,
                accepted_at: float, deadline: float) -> LanSession | None:
        try:
            prefix = read_exact(lambda size, expiry: raw_receive(raw, size, expiry), 64,
                                min(deadline, accepted_at + _PREFIX_SECONDS))
            with self._gate_transaction() as gate:
                if listener.current() is not True:
                    return None
                event = self._match_prefix(gate, prefix, listener)
            if event is None:
                return None
            tls = TlsStream(raw, event.pair.identity, server=True, deadline=min(deadline, monotonic() + 10))
            return self._publish(raw, tls, event, stream_id)
        except (FloatiError, OSError, EOFError):
            # A pre-gate error has sent nothing on this TCP stream.
            return None

    def _match_prefix(self, gate: GateState, prefix: bytes, listener: LanListener) -> _GateEvent | None:
        counter = int.from_bytes(prefix[24:32], "big")
        if prefix[:24] != b"\x03" + bytes(23) or not 1 <= counter <= MAX_INTEGER:
            return None
        matches = []
        for slot, dummy in enumerate(self._dummy):
            pair = gate.pairs[slot] if slot < len(gate.pairs) else None
            key = dummy if pair is None else pair.inbound_key
            matched = compare_digest(gate_prefix(key, counter)[32:], prefix[32:])
            if matched:
                matches.append(pair)
        if len(matches) != 1 or matches[0] is None:
            return None
        pair = matches[0]
        if (pair.grant is None or not pair.grant.matches(pair)
            or (pair.grant.name == "ssh") != isinstance(listener, StdioEndpoint)):
            return None
        image = gate.image()
        _, high_water, _ = require_gate_owner(image, pair.owner, pair.inbound)
        if high_water == MAX_INTEGER or counter <= high_water:
            return None
        successor = image.advance(pair.owner, pair.inbound, "in_hwm", counter)
        replace_gate(gate.storage, image, successor)
        return _GateEvent(pair, "listener", counter, listener.endpoint, listener)

    def dial(self, capability: Capability, record_id: str, sender: str, deadline: float) -> LanSession:
        jump_from = None
        for _ in range(2):
            remaining(deadline)
            attempt = self._authority.begin_local_dial(capability, record_id, sender)
            try:
                self._runtime.require()
                event, target = self._reserve(attempt, jump_from)
                return self._connect(event, target, attempt, deadline)
            except SilentClose:
                receipt = self._authority.finish_local_dial(attempt, "cross_peer_silent_close")
                jump_from = event.counter
            except ProtocolRefusal as exc:
                if exc.code in DIAL_FAILURES:
                    receipt = self._authority.finish_local_dial(attempt, exc.code, getattr(exc, "ssh_diagnostic", None))
                    exc.refusal_detail = {"receipt_id": receipt, "outcome": "UNKNOWN"}
                raise
            finally:
                self._authority.discard_local_dial(attempt)
        refusal = ProtocolRefusal("cross_peer_silent_close", "The peer closed before sending TLS bytes.")
        refusal.refusal_detail = {"outcome": "UNKNOWN", "receipt_id": receipt}
        raise refusal

    def _reserve(self, attempt: LocalDial, jump_from: int | None) -> tuple[_GateEvent, LanAddress]:
        source, = decode_frames(attempt.outbound_frame)
        record, = decode_frames(attempt.attempt_frame)
        with self._gate_transaction() as gate:
            if self._authority.dial_current(attempt) is not True:
                raise _gate_unproved()
            image = gate.image()
            pair = next((pair for pair in gate.pairs if pair.owner.pair_id == source["pair_id"]), None)
            if (pair is None or pair.outbound != source["direction"]
                or pair.owner.enable_id != source["enable_id"]
                or pair.owner.enable_generation != source["enable_generation"]):
                raise _gate_unproved()
            target = dial_target(pair)
            counter, _, _ = require_gate_owner(image, pair.owner, pair.outbound)
            if jump_from is not None:
                counter = max(counter, jump_from + _JUMP)
            if counter >= MAX_INTEGER:
                raise ProtocolRefusal("cross_gate_exhausted", "Unpair and pair again to renew the LAN counter.")
            successor = image.advance(pair.owner, pair.outbound, "out_next", counter + 1)
            replace_gate(gate.storage, image, successor)
        return _GateEvent(pair, "dialler", counter, record["id"]), target

    def _connect(self, event, target, attempt, deadline):
        process = raw = None
        handed_off = False
        try:
            tcp = None if isinstance(target, SshTarget) else _tcp_address(target)
            with self._gate_transaction() as gate:
                current = next((pair for pair in gate.pairs if pair.owner == event.pair.owner), None)
                if current is None or self._authority.dial_current(attempt) is not True or dial_target(current) != target:
                    raise _gate_unproved()
                if tcp is None:
                    if self._ssh_runtime is None:
                        raise ProtocolRefusal("cross_runtime_unsupported", "The selected SSH client has not been qualified.")
                    process = self._ssh_runtime.open(target, bootstrap=False)
                    raw = process.stream
                else:
                    family, address = tcp
                    raw = socket.socket(family, socket.SOCK_STREAM)
                    raw.setblocking(False)
                    result = raw.connect_ex(address)
                    if result not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EINTR):
                        raise _unreachable()
                with self._guard:
                    self._carriers[raw] = process or raw
            if tcp is not None:
                answer_by = min(deadline, monotonic() + _CONNECT_SECONDS)
                if (not select.select([], [raw], [], remaining(answer_by))[1]
                    or raw.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)):
                    raise _unreachable()
            try:
                raw_send(raw, gate_prefix(event.pair.outbound_key, event.counter), deadline)
            except (ConnectionResetError, BrokenPipeError) as exc:
                raise SilentClose from exc
            tls = TlsStream(raw, event.pair.identity, server=False, deadline=min(deadline, monotonic() + 10))
            session = self._publish(raw, tls, event, token_hex(16), dial=attempt)
            handed_off = True
            return session
        except (SilentClose, OSError, ValueError) as exc:
            if process is not None:
                result = process.outcome(min(deadline, monotonic() + 1))
                if result.exit_status != 0:
                    refusal = ProtocolRefusal("cross_transport_ssh_failed",
                                              process.peer_reason or "The selected SSH connection ended.")
                    refusal.ssh_diagnostic = result
                    raise refusal from None
            if isinstance(exc, SilentClose):
                raise
            raise _unreachable() from None
        finally:
            if not handed_off:
                if raw is not None:
                    self._close_carrier(raw)

    def _close_carrier(self, raw):
        with self._guard:
            owner = self._carriers.get(raw, raw)
        owner.close()
        with self._guard:
            self._carriers.pop(raw, None)

    def stop_outgoing(self):
        """Teardown effect after the journal fences new dials, including handshakes in flight."""
        with self._guard:
            streams = tuple(self._carriers)
        for stream in streams:
            self._close_carrier(stream)

    def _publish(self, raw, tls, event, stream_id, *, dial=None):
        if not self._authenticated.acquire(blocking=False):
            raise ProtocolRefusal("cross_lan_session_limit", "The local LAN session limit is reached.")
        owner = event.pair.owner
        body = {
            "id": "cross-open-" + stream_id, "kind": "remote_session_opened", "schema_version": 1,
            "enable_id": owner.enable_id, "enable_generation": owner.enable_generation, "pair_id": owner.pair_id,
            "local_side": event.side, "direction": event.direction, "gate_counter": event.counter,
            "owner_id": event.owner_id, "stream_id": stream_id, "peer_der_sha256": sha256(tls.peer_der()).hexdigest(),
        }
        try:
            live = _Live(raw, event, body)
            with self._guard:
                self._live[tls] = live
            session = LanSession(self, raw, tls)
            tls.permit_local_output = session._permit_local_output
            tls.enqueue_local_output = session._enqueue_local_output
            tls.check_local_output_inventory = session._check_local_output_inventory
            session.opened = self._authority.open_authenticated(body.copy(), tls, dial=dial)
            with self._guard:
                live.published = True
            return session
        except BaseException:
            self._forget(tls)
            raise

    def _forget(self, stream):
        with self._guard:
            live = self._live.pop(stream, None)
        if live is not None:
            self._authenticated.release()
        return live is not None

    def authenticate_open(self, proof: Mapping[str, object], stream: object) -> bool:
        """Journal callback. The caller holds the cross lock and checks publication/scope."""
        if not isinstance(stream, TlsStream):
            return False
        with self._guard:
            live = self._live.get(stream)
        if live is None or live.body != proof or live.raw.fileno() < 0:
            return False
        event = live.event
        if event.listener is not None and event.listener.current() is not True:
            return False
        try:
            gate = self._gate_state(self._authority.current_gate(existing_open=live.published))
            image = gate.image()
            pair = next((pair for pair in gate.pairs if pair.owner == event.pair.owner), None)
            if (pair is None or pair.role != event.pair.role or pair.grant != event.pair.grant
                or not compare_digest(pair.root, event.pair.root)
                or not compare_digest(pair.identity.local_der, event.pair.identity.local_der)
                or not compare_digest(pair.identity.peer_der, stream.peer_der() or b"")):
                return False
            outbound, inbound, _ = require_gate_owner(image, pair.owner, event.direction)
            return event.counter <= inbound if event.side == "listener" else event.counter < outbound
        except (FloatiError, OSError):
            return False


def _unreachable():
    return ProtocolRefusal("cross_transport_unreachable", "The selected LAN destination could not be reached.")


def _bound_address(stream: socket.socket) -> LanAddress:
    bound = stream.getsockname()
    host = bound[0]
    if len(bound) == 4 and bound[3] and "%" not in host:
        host = f"{host}%{bound[3]}"
    return LanAddress(host, bound[1])


class StdioEndpoint:
    """The stdio process registers independently before the first protocol byte."""

    def __init__(self, transport, journal, start_token, *, owner):
        self._transport, self._journal, self._owner = transport, journal, owner
        self.endpoint = journal.register_stdio(Capability("I", verb="endpoint_start"), start_token, owner=owner)

    def current(self):
        return self._journal.stdio_current(self.endpoint, owner=self._owner)

    def accept_pipes(self, reader, writer, deadline):
        stream = StdioStream(reader, writer)
        session = None
        try:
            session = self.accept(stream, deadline)
            return session
        finally:
            if session is None:
                stream.close()

    def accept(self, stream, deadline):
        self._transport._runtime.require()
        with self._transport._gate_transaction() as gate:
            gate.image()
            if self.current() is not True:
                raise _gate_unproved()
        return self._transport._accept(self, stream, token_hex(16), monotonic(), deadline)


class LanListener:
    def __init__(self, transport, stream, approved, endpoint, bound):
        self._transport, self._stream, self._approved, self.endpoint = transport, stream, approved, endpoint
        self.address = bound

    def current(self) -> bool:
        return (self._stream.fileno() >= 0
                and self._transport._authority.listener_current(self._approved, self.endpoint) is True)

    def accept(self, deadline: float) -> LanSession | None:
        """Take and authenticate one connection by one deadline. No application handler runs here."""
        raw = self.take(deadline)
        return None if raw is None else self.authenticate(raw, monotonic(), deadline)

    def take(self, deadline: float) -> socket.socket | None:
        """The next waiting connection, unread, or None at the deadline."""
        while select.select([self._stream], [], [], remaining(deadline))[0]:
            try:
                return self._stream.accept()[0]
            except BlockingIOError:
                continue
        return None

    def fileno(self) -> int:
        return self._stream.fileno()

    def authenticate(self, raw, accepted_at: float, deadline: float) -> LanSession | None:
        """Gate and authenticate one taken connection. At most 16 are unauthenticated at once."""
        try:
            address = ipaddress.ip_address(raw.getpeername()[0])
        except (OSError, ValueError):
            raw.close()
            return None
        address = getattr(address, "ipv4_mapped", None) or address
        pending = self._transport._pending_by_address
        with self._transport._pending_lock:
            count = pending.get(address, 0)
            if count >= 4 or not self._transport._unauthenticated.acquire(blocking=False):
                raw.close()
                return None
            pending[address] = count + 1
        session = None
        try:
            session = self._transport._accept(self, raw, token_hex(16), accepted_at, deadline)
            return session
        finally:
            with self._transport._pending_lock:
                pending[address] -= 1
                if not pending[address]:
                    del pending[address]
                self._transport._unauthenticated.release()
            if session is None:
                raw.close()

    def close(self) -> None:
        self._stream.close()


class LanSession:
    """Private handoff to the local stream owner after a published open.

    The owner must route frames through the journal's scoped ingress and
    local output APIs and serialize socket I/O through this owner. This
    transport does not interpret or dispatch frames.
    """

    def __init__(self, transport, raw, stream):
        self._transport, self._raw, self._stream = transport, raw, stream
        self.tls = stream.evidence
        self._output_direction = None
        self._output_frame = None
        self._output_inventory = None
        now = monotonic()
        self._ends = now + 1800
        self._idle = now + 60

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _permit_local_output(self, direction: str) -> bool:
        return self._output_direction == direction and self._output_frame is None

    def _check_local_output_inventory(self, journal_id, records) -> bool:
        return self._output_inventory is not None and self._output_inventory(journal_id, records)

    def _enqueue_local_output(self, frame: bytes) -> bool:
        size = int.from_bytes(frame[:4], "big")
        if self._output_direction is None or self._output_frame is not None or not 0 < size <= _MAX_FRAME:
            return False
        if len(frame) != size + 4:
            return False
        self._output_frame = frame[4:]
        return True

    def _flush_local_output(self, deadline: float) -> None:
        frame = self._output_frame
        self._output_frame = self._output_direction = self._output_inventory = None
        self._send_frame(frame, deadline)

    def wait_readable(self, until: float, wake=None) -> str:
        """Wait without reading: "frame" once stream bytes are ready, "wake" if `wake` fired first, "timeout".

        The stream's one owner uses this to multiplex the peer with local requests, so
        no other thread ever touches the stream. A carrier that cannot be selected
        reports "frame", and the owner falls back to a plain bounded read.
        """
        buffered = getattr(self._stream, "buffered", None)
        if buffered is not None and buffered():
            return "frame"
        carrier = self._raw if hasattr(self._raw, "fileno") else getattr(self._raw, "stream", None)
        if carrier is None or not hasattr(carrier, "fileno"):
            return "frame"
        watched = [carrier] if wake is None else [carrier, wake]
        ready = select.select(watched, [], [], max(0.0, until - monotonic()))[0]
        if carrier in ready:
            return "frame"
        return "wake" if ready else "timeout"

    def _deadline(self, deadline: float) -> float:
        return min(deadline, self._ends, self._idle, monotonic() + 10)

    def _receive_frame(self, deadline: float) -> bytes:
        try:
            size = int.from_bytes(read_exact(self._stream.receive, 4, self._deadline(deadline)), "big")
            if not 0 < size <= _MAX_FRAME:
                raise ProtocolRefusal("cross_lan_frame_invalid", "The LAN frame exceeds the frame bounds.")
            payload = read_exact(self._stream.receive, size, self._deadline(deadline))
            self._idle = monotonic() + 60
            return payload
        except (FloatiError, OSError, EOFError):
            self.close()
            raise

    def _send_frame(self, payload: bytes, deadline: float) -> None:
        if not 0 < len(payload) <= _MAX_FRAME:
            raise ProtocolRefusal("cross_lan_frame_invalid", "The LAN frame exceeds the frame bounds.")
        try:
            self._stream.send(len(payload).to_bytes(4, "big") + payload, self._deadline(deadline))
            self._idle = monotonic() + 60
        except (OSError, EOFError):
            self.close()
            raise

    def close(self) -> None:
        self._output_frame = self._output_direction = self._output_inventory = None
        try:
            self._transport._close_carrier(self._raw)
        finally:
            if self._transport._forget(self._stream):
                self._transport._authority.close_authenticated(self.opened)


def join_channel(target, deadline, *, cert, key, runtime, ssh_runtime=None, password=None):
    """Open the joining role's bootstrap stream for its just-attended local choice."""
    from .cross_lan_tls import SshPairChannel

    runtime.require()
    remaining(deadline)
    if type(target) is SshTarget:
        if ssh_runtime is None:
            raise ProtocolRefusal("cross_runtime_unsupported", "The selected SSH client has not been qualified.")
        process = ssh_runtime.open(target, bootstrap=True)
        return SshPairChannel(process, cert, key, runtime, password=password)
    if type(target) is not DirectTarget:
        raise missing_grant()
    host = target.host[1:-1] if target.host.startswith("[") else target.host
    family, address = _tcp_address(LanAddress(host, target.port))
    stream = socket.socket(family, socket.SOCK_STREAM)
    try:
        stream.settimeout(remaining(deadline))
        stream.connect(address)
        return LanPairChannel(stream, "T", cert, key, runtime, password=password)
    except BaseException:
        stream.close()
        raise
