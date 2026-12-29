"""Attended pair-show and pair-join over an injected authenticated channel."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from hmac import compare_digest
import json
import re
from secrets import token_bytes
import shlex
import termios
import textwrap
from time import monotonic
from typing import Callable, ContextManager, Optional, Protocol

from . import cross_pair_codes as codes
from .copy import register
from .cross_dial import selected_target, missing_grant
from .cross_ssh import SshTarget
from .cross_panel import PanelLifecycle
from .errors import FloatiError, ProtocolRefusal
from .framing import FrameError, decode_frames


_MAX_MESSAGE = 16 * 1024
_POLICY = int.from_bytes(codes.POLICY, "big")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_DESCRIPTOR = {"v", "enable_id", "salt", "label_hint", "lan", "ssh_launcher"}
_CLASSES = frozenset({"host_key_verification_failed", "permission_denied", "connection_refused",
                      "connection_timed_out", "could_not_resolve", "other"})


class PairChannel(Protocol):
    """One selected stream. Authentication proves both leaves on that stream."""

    def send(self, payload: bytes, deadline: float) -> None: ...
    def receive(self, deadline: float) -> bytes: ...
    def authenticate(self, *, role: str, local_der: bytes, peer_der: bytes, deadline: float) -> bytes: ...
    def close(self) -> None: ...


class PairSurface(Protocol):
    """A selected local input/output route with no managed history or echo."""

    isolated: bool

    def clear(self) -> None: ...
    def draw(self, display: str) -> None: ...
    def read_code(self, deadline: float) -> str: ...
    def confirm_transport(self, role: str, selection: dict, deadline: float) -> bool: ...
    def draw_transport_comparison(self, role, tag, code, peer_label, selection, allowlist, wake_list,
                                  *, accepted_address) -> None: ...


class PairOpening(Protocol):
    opening_id: str
    token: str
    enable_id: str
    enable_generation: int


class PairBackend(Protocol):
    """Each effect is scoped to a local opening, independent of its wire ID."""

    def exclusive(self) -> ContextManager: ...
    def open(self, role: str) -> PairOpening: ...
    def stage(self, opening: PairOpening) -> bytes: ...
    def check_candidate(self, opening: PairOpening, pair_id: str, label: str) -> None: ...
    def activate(self, opening: PairOpening, activation: Activation, gate_root: bytes, stream: PairChannel) -> None: ...
    def deposit_final(self, opening: PairOpening, output: FinalOutput) -> None: ...
    def observe(self, opening: PairOpening, activation: Activation) -> None: ...
    def finish(self, opening: PairOpening) -> PairOutcome: ...


@dataclass(frozen=True)
class Activation:
    opening_id: str
    wire_id: str
    pair_id: str
    role: str
    label: str
    peer_der: bytes = field(repr=False)
    peer_descriptor: bytes = field(repr=False)
    transcript_receipt_digest: str
    rendered_digest: str
    allowlist: tuple
    wake_list: tuple
    local_der_sha256: str
    policy: int = _POLICY
    local_transport: Optional[bytes] = field(default=None, repr=False)

    def transport_record(self, opening):
        """Build the local activation submitted to the journal's attended writer."""
        if self.local_transport is None or self.opening_id != opening.opening_id or self.role != opening.role:
            raise missing_grant()
        return dict(kind="cross_pair_active", schema_version=2, id="cross-pair-active-" + self.pair_id,
                    enable_id=opening.enable_id, enable_generation=opening.enable_generation,
                    ceremony_token=opening.token, opening_id=self.opening_id, ceremony_id=self.wire_id,
                    pair_id=self.pair_id, role=self.role, label=self.label, peer_der=self.peer_der.hex(),
                    peer_sha256=self.peer_sha256, peer_descriptor=json.loads(self.peer_descriptor),
                    policy=self.policy, allowlist=list(self.allowlist), wake_list=list(self.wake_list),
                    local_der_sha256=self.local_der_sha256, transcript_receipt_digest=self.transcript_receipt_digest,
                    human_act={"channel": "controlling_terminal", "rendered_digest": self.rendered_digest},
                    transport=json.loads(self.local_transport))

    @property
    def peer_sha256(self) -> str:
        return sha256(self.peer_der).hexdigest()


class FinalOutput:
    """One nonblocking deposit, bound to the original stream and activation."""

    def __init__(self, stream: PairChannel, activation: Activation, proof: bytes):
        self._stream = stream
        self._activation = activation
        if activation.role not in ("S", "T") or type(proof) is not bytes or len(proof) != 32:
            raise _protocol()
        _hex(activation.wire_id, 16)
        _hex(activation.pair_id, 16)
        role = activation.role
        self._payload = codes.canonical({
            "t": "final_" + role, "ceremony_id": activation.wire_id, "pair_id": activation.pair_id,
            "kc_" + role: proof.hex(),
        })
        self._queued = False
        self._spent = False

    @property
    def stream(self) -> PairChannel:
        return self._stream

    @property
    def activation(self) -> Activation:
        return self._activation

    @property
    def queued(self) -> bool:
        return self._queued

    def enqueue(self) -> None:
        if self._queued or self._spent:
            raise _protocol()
        self._queued = True

    def flush(self, deadline: float) -> bool:
        if not self._queued or self._spent:
            return False
        self._spent = True
        self.stream.send(self._payload, deadline)
        return True


@dataclass(frozen=True)
class Diagnostic:
    classification: str
    exit_status: Optional[int]
    signal: Optional[int]

    def __post_init__(self):
        exit_valid = type(self.exit_status) is int and 0 <= self.exit_status <= 255
        signal_valid = type(self.signal) is int and 1 <= self.signal <= 255
        if (type(self.classification) is not str or self.classification not in _CLASSES
            or not ((self.exit_status is None and self.signal is None)
                    or (exit_valid and self.signal is None) or (signal_valid and self.exit_status is None))):
            raise ProtocolRefusal("cross_transport_diagnostic_invalid", "The transport outcome is unavailable.")

    def record(self) -> dict:
        return {"class": self.classification, "exit_status": self.exit_status, "signal": self.signal}


def _transport_diagnostic(value) -> Diagnostic:
    if type(value) is Diagnostic:
        try:
            return Diagnostic(value.classification, value.exit_status, value.signal)
        except (AttributeError, ProtocolRefusal):
            pass
    return Diagnostic("other", None, None)


class TransportFailure(Exception):
    def __init__(self, diagnostic: Diagnostic, *, expired_at=None):
        super().__init__("The pairing channel closed.")
        self.diagnostic = diagnostic
        self.expired_at = expired_at


class PairUnreached(ProtocolRefusal):
    """A direct join that got no pairing message from `address`. `phrase` is the dial phrase a send uses for it."""

    def __init__(self, code: str, address: str, phrase: str):
        super().__init__(code, "No pairing message came from the address.")
        self.address, self.phrase = address, phrase


@dataclass(frozen=True)
class PairOutcome:
    state: str
    pair_id: Optional[str]
    message: str
    remedy: Optional[str] = None
    diagnostic: Optional[Diagnostic] = None
    peer_reported_commit: bool = False
    only_receives_from: Optional[str] = None  # The new pair's label, when this machine recorded no route to it.
    ended_alone: bool = False  # Nothing was saved and no person stopped it: such a pairing never exits 0.
    cause: Optional[str] = None
    phase: Optional[str] = None
    advisory: Optional[str] = None
    verified_final: Optional[str] = None
    verified_pair_id: Optional[str] = None
    destination: Optional[str] = None


_SCREENS = {
    "absent": "Nothing was paired here.",
    "unknown": "Pairing here could not be verified.",
    "unconfirmed": "Paired here. No confirmation was recorded here.",
    "seen": "Paired here. The other machine proved possession during pairing.",
    "reported": "Paired here. The other machine reported its commit.",
}


def outcome(state: str, pair_id: Optional[str] = None, root: Optional[str] = None) -> PairOutcome:
    """A settled local result. `root` is the effective root this result was read from.

    The unconfirmed remedy is a runnable command (P17), so it needs that root.
    """
    remedy = None
    if state == "unconfirmed":
        _hex(pair_id, 16)
        if not isinstance(root, str) or not root:
            raise ValueError("an unconfirmed result needs its effective root for the unpair remedy")
        remedy = f"floati cross unpair --root {shlex.quote(root)} --pair-id {pair_id}"
    return PairOutcome(state, pair_id, _SCREENS[state], remedy)


def panel_field(value: str) -> str:
    """Keep complete escape sequences within the terminal field limit."""
    pieces = []
    remaining = 157
    for character in value:
        escaped = json.dumps(character, ensure_ascii=True)[1:-1]
        if len(escaped) > remaining:
            return "".join(pieces) + "..."
        pieces.append(escaped)
        remaining -= len(escaped)
    return "".join(pieces)


SHOW_ADDRESS_REMEDY = register("cross.pair.show_address.remedy", "For --address, use this machine's IP address and "
                               "the port Floati listens on. The port must be between 1 and 65535.",
                               "cross pair show address refusal; DRAFT-OPUS 2026-12-22")
_SIZE_DETAIL = register("cross.pair.size.detail", "The pairing instructions do not fit in this terminal.",
                        "local pairing result; DRAFT-OPUS 2026-12-22")
_SIZE_REMEDY = register("cross.pair.size.remedy", "Make the terminal larger and start pairing again.",
                        "local pairing result; DRAFT-OPUS 2026-12-22")
_GRANT_DETAIL = register("cross.pair.grant.detail", "This terminal cannot show both access lists in full.",
                         "local pairing result; DRAFT-OPUS 2026-11-26")
_GRANT_REMEDY = register("cross.pair.grant.remedy",
                         "Use a supported terminal large enough to show every name, then start again.",
                         "local pairing result; DRAFT-OPUS 2026-11-26")
_UNREACHED = register("cross.pair.unreached", "Nothing was paired here. Floati could not reach {address}: {phrase}.",
                      "cross pair join result; OPUS-RULED 2026-12-23")
_UNREACHED_REMEDY = register(
    "cross.pair.unreached.remedy",
    "Check the address, and that both machines are on the same network or VPN. On the other machine, floati cross "
    "status --root ROOT shows whether it is listening. ROOT is its Floati folder. If it is a Mac, check its firewall "
    "too. Then start again on both.", "cross pair join result; OPUS-RULED 2026-12-24")
_LAUNCHER_MISMATCH = "cross_pairing_launcher_mismatch"
_LOCAL_REASONS = {_LAUNCHER_MISMATCH, "cross_pair_port_unavailable"}
_LAUNCHER_DETAIL = register("cross.pair.launcher_mismatch.detail", "That machine's Floati is not at the "
                            "launcher path you typed.", "cross pair join result; DRAFT-OPUS 2026-12-22")
_LAUNCHER_REMEDY = register("cross.pair.launcher_mismatch.remedy", "Find the launcher path on that machine, "
                            "then pair again.", "cross pair join result; DRAFT-OPUS 2026-12-22")


_ONE_WAY = tuple(register(f"cross.pair.one_way.{name}", text, "pairing result; DRAFT-OPUS 2026-12-22")
                 for name, text in (
    ("now", "This machine can send to {label} only while {label} is connected here."),
    ("next", "To send from here at any time, pair once more with the other machine showing the code, and give that "
             "pair its own label.")))


def one_way_lines(label):
    """What a machine without a route is told once it has paired. Lines break between words at 80 columns."""
    return [line for text in _ONE_WAY for line in textwrap.wrap(
        text.format(label=label), 79, break_long_words=False, break_on_hyphens=False)]


def _protocol():
    return ProtocolRefusal("cross_pairing_protocol", "The pairing message did not match this step.")


def _hex(value, size: Optional[int] = None) -> bytes:
    if (not isinstance(value, str) or not value or len(value) % 2
        or (size is not None and len(value) != size * 2) or not re.fullmatch("[0-9a-f]+", value)):
        raise _protocol()
    return bytes.fromhex(value)


def _descriptor(value) -> dict:
    if not isinstance(value, dict) or value.keys() != _DESCRIPTOR or type(value["v"]) is not int or value["v"] != 5:
        raise _protocol()
    _hex(value["enable_id"], 16)
    _hex(value["salt"], 16)
    lan = value["lan"]
    if (not isinstance(lan, list) or len(lan) > 16 or any(not isinstance(item, str) or len(item) > 256 for item in lan)
        or not isinstance(value["label_hint"], str) or len(value["label_hint"]) > 256
        or not isinstance(value["ssh_launcher"], str) or len(value["ssh_launcher"]) > 512):
        raise _protocol()
    return value


def _contribution(body: dict) -> codes.Contribution:
    return codes.Contribution(_hex(body["cert_der"]), _hex(body["desc_digest"], 32), _hex(body["nonce"], 32))


def _opened(value: codes.Contribution) -> dict:
    return dict(cert_der=value.leaf.hex(), desc_digest=value.descriptor_digest.hex(), nonce=value.nonce.hex())


class JoinTimeout(TimeoutError):
    """The listener was still waiting for a join at expiry."""


class _Expired(TimeoutError):
    def __init__(self, phase, *, operation=None, started=None, diagnostic=None):
        self.phase = phase
        self.operation = operation or phase
        self.started = started
        self.diagnostic = diagnostic


@contextmanager
def _waiting(phase, deadline, expires, clock):
    """Preserve measured read expiry before SSH diagnostic collection."""
    from .cross_lan_tls import PairReadTimeout
    from .cross_pair_surface import EntryTimeout

    started = monotonic()
    try:
        yield
    except (TransportFailure, TimeoutError) as exc:
        if isinstance(exc, (PairReadTimeout, TransportFailure)):
            if exc.expired_at is None:
                raise
            if exc.expired_at < deadline:
                phase = "final_S_frame"
                deadline = exc.expired_at
        elif clock() < deadline and not started <= deadline <= monotonic():
            raise
        if phase == "join" and not isinstance(exc, JoinTimeout):
            phase = "connect"
        raise _Expired("ceremony" if deadline == expires else phase, operation=phase,
                       started=exc.started if isinstance(exc, EntryTimeout) else None,
                       diagnostic=exc.diagnostic if isinstance(exc, TransportFailure) else None) from None


class _Exchange:
    def __init__(self, channel: PairChannel, expires: float, clock):
        self.channel = channel
        self.join_deadline = None
        self.expires = expires
        self.clock = clock

    def deadline(self, seconds=30) -> float:
        deadline = min(self.expires, self.clock() + seconds)
        if self.join_deadline is not None:
            deadline = min(deadline, self.join_deadline)
        self.check(deadline)
        return deadline

    def check(self, deadline: float, phase="wire") -> None:
        if self.clock() >= deadline:
            raise _Expired("ceremony" if deadline == self.expires else phase, operation=phase)

    def send(self, kind: str, **fields) -> None:
        payload = codes.canonical(dict(fields, t=kind))
        if len(payload) > _MAX_MESSAGE:
            raise _protocol()
        deadline = self.deadline()
        with _waiting("wire", deadline, self.expires, self.clock):
            self.channel.send(payload, deadline)
        self.check(deadline)

    def receive(self, kind: str, *keys: str, seconds=30, start_deadline=None) -> dict:
        receive_started = getattr(self.channel, "receive_started", None)
        phase = kind if kind in {"final_S", "final_T"} else "wire"
        if start_deadline is not None and callable(receive_started):
            deadline = min(self.expires, start_deadline)
            self.check(deadline, phase)
            receive = receive_started
        else:
            deadline = self.deadline(seconds)
            receive = self.channel.receive
        with _waiting(phase, deadline, self.expires, self.clock):
            payload = receive(deadline)
        self.check(deadline, phase)
        if not isinstance(payload, bytes) or len(payload) > _MAX_MESSAGE:
            raise _protocol()
        try:
            rows = decode_frames(payload + b"\n")
            if len(rows) == 1 and isinstance(rows[0], dict):
                row = rows[0]
                if row.keys() == {"t", *keys} and row["t"] == kind and codes.canonical(row) == payload:
                    return row
        except (FrameError, ValueError, RecursionError):
            pass
        raise _protocol()

    def authenticate(self, role: str, own: bytes, peer: bytes) -> None:
        deadline = self.deadline()
        with _waiting("wire", deadline, self.expires, self.clock):
            actual = self.channel.authenticate(role=role, local_der=own, peer_der=peer, deadline=deadline)
        self.check(deadline)
        if not isinstance(actual, bytes) or not compare_digest(peer, actual):
            raise ProtocolRefusal("cross_pairing_possession", "The channel did not prove the exchanged leaf.")


@dataclass
class _Testimony:
    return_shown: bool = False
    verified_final: Optional[str] = None
    verified_pair_id: Optional[str] = None
    cause: Optional[str] = None
    phase: Optional[str] = None
    operation: Optional[str] = None
    started: Optional[bool] = None
    mismatch: bool = False
    declined: bool = False  # The person did not confirm the route.
    unreached: Optional[PairUnreached] = None


_BUSY_STAMP = "pairing result when this folder's lock was busy; OPUS-RULED 2026-12-23"
_BUSY = register("cross.pair.busy", "Floati was busy with other work in this folder.", _BUSY_STAMP)
_BUSY_NOTHING = register("cross.pair.busy.nothing", "Nothing was paired here. Floati was busy with other work in this "
                         "folder. Run the same command again.", _BUSY_STAMP)
_BUSY_CAUSE = "ledger_lock_timeout"


_CHECK_ATTEMPT = ('Check the other screen you just used. If it says "Paired here" for this attempt, '
                  'use its unpair command there before trying again. If you cannot identify that attempt, '
                  'check status there first.')


def _ssh_explanation(diagnostic, selection):
    alias = selection.get("alias")
    host = alias or selection["host"]
    address = alias or f'{host}:{selection["port"]}'
    kind = diagnostic.classification
    if kind == "host_key_verification_failed":
        return ("SSH does not know that machine's host key, or the key has changed. "
                "Floati never adds or replaces host keys.",
                "Connect to it once yourself with SSH, check the fingerprint with whoever runs that machine, "
                "then pair again. If the key changed and you did not expect it, stop.")
    if kind == "permission_denied":
        return ("That machine refused the SSH login. Floati uses your SSH keys and agent "
                "and cannot prompt for a password.",
                "Check that you can log in to the selected machine with an SSH key and no password prompt.")
    if kind == "connection_refused":
        return (f"Nothing accepted the SSH connection at {address}.",
                "Check the SSH address and port, and that SSH is listening there, then retry.")
    if kind == "connection_timed_out":
        return (f"{address} did not answer within 10 seconds.",
                "Check the address and that you can reach that machine over the selected route, then retry.")
    if kind == "could_not_resolve":
        return (f"The name {host} did not resolve.",
                "Check the spelling and that this machine can resolve the name, then retry.")
    target = alias or f'{selection["user"]}@{address}'
    detail = "SSH ended. Floati keeps none of SSH's own output."
    if diagnostic.exit_status is not None or diagnostic.signal is not None:
        reason = (f"exit status {diagnostic.exit_status}" if diagnostic.exit_status is not None
                  else f"signal {diagnostic.signal}")
        detail = f"SSH ended ({reason}). Floati does not keep SSH's own output."
    return detail, f"Test the SSH connection to {target} in your terminal to see the error."


def _status_command(root):
    if isinstance(root, str) and root.startswith("/") and root.isprintable():
        return f"floati cross status --root {shlex.quote(root)}"
    return None


def _active_refusal(code, label, root):
    if code == "cross_pairing_collision":
        # Opening and ceremony conflicts do not prove this pair was used before.
        return "The pairing attempt has a conflicting identity.", "Start a new pairing."
    if code == "cross_pair_label_in_use":
        return (f'The name "{label}" already belongs to an active pair here.',
                "Choose another name, or unpair that pair first.")
    if code == "cross_pair_capacity":
        remedy = "Unpair one you no longer use."
        status = _status_command(root)
        if status:
            remedy += f" To list the active pairs, run\n{status}"
        return "This Floati folder already has 64 active pairs.", remedy
    return None


def _live_result(result, facts, role, label, root, selection):
    result, lines = _settled_result(result, facts, role, label, root, selection)
    if facts.cause == _BUSY_CAUSE and result.state in {"absent", "unknown"}:
        if result.state == "unknown":
            return result, [lines[0], _BUSY, *lines[1:]]
        # Where the other machine may have saved, its check stays the next step.
        said = [_BUSY, *lines] if result.advisory or facts.verified_final else [_BUSY_NOTHING]
        return result, said
    if result.state == "absent" and not (result.advisory or facts.verified_final or facts.phase):
        refusal = _active_refusal(facts.cause, label, root)
        if refusal:
            detail, remedy = refusal
            # Budget the status command as its own logical line.
            return replace(result, remedy=remedy), f"{detail} {result.message} {remedy}".split("\n")
    if (result.diagnostic is None or role != "T" or selection["name"] != "ssh"
            or selection["mode"] not in ("strict", "delegated") or facts.cause or facts.phase):
        return result, lines

    detail, advice = _ssh_explanation(result.diagnostic, selection)
    if result.state != "absent":
        # Keep local testimony first and never recommend retrying a possible save.
        return result, [*lines, detail]
    result = replace(result, cause="cross_transport_ssh_failed")
    if facts.verified_final == "S":
        return result, [detail, *lines]
    if result.advisory == "absent_after_return_shown":
        # The same-attempt check must be the last instruction until the peer is known.
        return result, [f"{detail} {lines[0]}"]
    return result, [f"{detail} {lines[0]} {advice}"]


def _settled_result(result, facts, role, label, root, selection):
    """Present this attempt only. Trust and local identity come exclusively from finish."""
    state, pair_id = result.state, result.pair_id
    status = _status_command(root)
    if pair_id:
        _hex(pair_id, 16)
    if state in {"unconfirmed", "seen", "reported"}:
        local = f'Paired here with "{label}".'
        if state == "unconfirmed":
            answer = ("This machine has no saved answer from the other one." if facts.verified_final == "T"
                      else "This machine did not hear back from the other one.")
            lines = [f"{local} {answer}", f"Pair ID: {pair_id}"]
        else:
            answer = ("The other machine answered after this machine saved the pairing." if state == "seen"
                      else "The other machine said it saved the pairing first.")
            lines = [local, answer, 'Check its screen for "Paired here" and this pair ID.', f"Pair ID: {pair_id}"]
        if result.only_receives_from is not None:
            lines.extend(one_way_lines(result.only_receives_from))
        if state == "unconfirmed":
            lines.extend([
                "This machine cannot tell whether the other one saved this pair.", "",
                "Check the other screen you just used.",
                '  "Paired here" with this ID: both screens show this pair was saved. You can keep it.',
                '  "Nothing was paired here" for this attempt: remove the pair here, then try again.',
                "  Screen gone or uncertain: on the other machine, open a terminal in its enabled",
                "  Floati folder and check what it saved there:",
                '    floati cross status --root "$PWD"', "",
                "If you cannot match that result to this attempt, the other side is still unknown.",
                "You can choose to remove this local pair and pair again.", "",
            ])
            if result.remedy and result.remedy.isprintable():
                lines.extend(["To remove this pair here:", f"  {result.remedy}"])
            if status:
                lines.extend(["To check what was saved here:", f"  {status}"])
        return replace(result, message=lines[0]), lines

    if state == "unknown":
        lines = [result.message]
        if status:
            lines = ["Floati cannot tell whether this machine saved the pairing.",
                     "Check what was saved here:", f"  {status}",
                     "If the result is still uncertain, check the other machine's screen too.",
                     "Its answer can tell you only what was saved there."]
        if facts.verified_final == "S":
            lines.append("The other machine said it saved its side.")
        if facts.verified_final == "T":
            lines.append("Floati cannot tell whether the answer was saved here.")
        known = pair_id or facts.verified_pair_id
        if known:
            lines.append(f"Pair ID: {known}")
        return replace(result, message=lines[0]), lines

    if state != "absent":
        return result, [result.message]
    if facts.unreached is not None:
        said = _UNREACHED.format(address=facts.unreached.address, phrase=facts.unreached.phrase)
        return replace(result, remedy=_UNREACHED_REMEDY), [said, _UNREACHED_REMEDY]
    if facts.verified_final == "S":
        return result, [f"This machine could not save the pairing. {result.message} "
                        f"The other machine said it saved its side. Check its screen for pair {facts.verified_pair_id}. "
                        "If it shows that pair saved, use its unpair command there before trying again."]
    if facts.mismatch:
        destination = None
        if role == "S":
            retry = ("Either it was mistyped, or it came from a different pairing's screen. "
                     "Check the other machine's screen too. Start a new pairing.")
        else:
            retry = ("Either it was mistyped, or this machine is connected to something other than the screen "
                     "you read. Floati cannot tell which. Start a new pairing and type carefully. "
                     "If it fails to match a second time, stop. ")
            if selection["name"] == "direct":
                destination = selection["address"]
                retry += f"Check that {destination} is the machine you mean before trying again."
            else:
                destination = selection.get("alias") or f'{selection["host"]}:{selection["port"]}'
                retry += "Check that the SSH destination you chose is the machine you mean before trying again."
        return replace(result, remedy=retry, destination=destination), [f"That code does not match. {result.message} {retry}"]
    if facts.cause == "cross_pairing_possession":
        retry = "Do not try again until you know which machine answered."
        if role == "T":
            destination = (selection["address"] if selection["name"] == "direct" else
                           selection.get("alias") or f'{selection["host"]}:{selection["port"]}')
            retry = f"Do not retry until you know what answered at {destination}."
        text = f"The other end could not prove it holds the key it presented. {result.message} "
        if role == "T" and facts.return_shown:
            result = replace(result, advisory="absent_after_return_shown")
            text += "The other machine may have paired alone. " + _CHECK_ATTEMPT + " "
        return replace(result, remedy=retry), [text + retry]
    if facts.cause == "cross_pairing_self":
        retry = "Choose two different roots and start again."
        return replace(result, remedy=retry), ["Both ends are the same Floati root, or one is a copy of the other. "
                                               f"A root cannot pair with itself. {result.message} {retry}"]
    cause = ""
    if facts.cause == "interrupted":
        cause = "Stopped. "
    elif facts.cause == "cross_pairing_protocol":
        cause = "The other end did not follow the pairing exchange. "
    elif facts.phase == "ceremony":
        cause = "Time ran out while waiting for the other machine. "
    if role == "T" and facts.return_shown:
        if (facts.phase in {"final_S", "final_S_frame"}
                or (facts.phase == "ceremony" and facts.operation == "final_S")):
            text = f"The other machine did not answer in time. {result.message} It may have paired alone."
        else:
            text = f"{cause}{result.message} The other machine may have paired alone."
        return replace(result, advisory="absent_after_return_shown"), [text + " " + _CHECK_ATTEMPT]
    if facts.cause == "interrupted":
        return result, [f"{cause}{result.message} Nothing more to do here."]
    if facts.cause == "cross_pairing_protocol":
        retry = "Nothing you typed caused this. Check that both machines run the same Floati version."
        return replace(result, remedy=retry), [f"{cause}{result.message} {retry}"]
    if facts.phase:
        if facts.operation == "route":
            return result, [f"Time ran out before you confirmed the connection. {result.message} "
                            "Start again when you can reach both machines."]
        if facts.operation == "comparison":
            if facts.started is None:
                return result, [f"Time ran out. {result.message} Start again when you can reach both machines."]
            cause = ("Time ran out before a code was typed." if facts.started is False
                     else "Time ran out before a complete code was entered.")
            return result, [f"{cause} {result.message} Start again when you can reach both machines."]
        if facts.phase == "join":
            return result, [f"No machine joined within 2 minutes. {result.message} "
                            "Start again when you can reach both machines."]
        return result, [f"Time ran out while waiting for the other machine. {result.message} "
                        "Check its screen, then start again when both machines are ready."]
    return result, [result.message]


class Pairing:
    def __init__(self, backend: PairBackend, panels: Optional[PanelLifecycle] = None, *, clock=monotonic):
        self.backend = backend
        self.clock = clock
        self.panels = panels if panels is not None else PanelLifecycle()

    def run(self, role: str, surface: PairSurface, connect: Callable[[object, float], PairChannel], *,
            label: str, address: str, label_hint: str, lan=(), ssh_launcher="", allowlist=(), wake_list=(),
            transport=None, expires=None) -> PairOutcome:
        if role not in ("S", "T") or not isinstance(label, str) or not _LABEL.fullmatch(label):
            raise ProtocolRefusal(
                "cross_pair_label_invalid",
                "The name for this pair must be 1 to 64 letters, digits, dots, underscores or "
                "hyphens, and start with a letter or digit.",
                "Choose a name in that form and retry.")
        if transport is None:
            raise missing_grant()
        choice = codes.canonical(transport)
        selected = selected_target(json.loads(choice), role)
        if (not callable(getattr(surface, "confirm_transport", None))
            or not callable(getattr(surface, "draw_transport_comparison", None))):
            raise ProtocolRefusal("cross_panel_unavailable", "This terminal cannot confirm a transport choice.")
        with self.backend.exclusive():
            attempt = self.panels.begin(surface, role)
            try:
                expires = min(expires, self.clock() + 600) if expires is not None else self.clock() + 600
                if self.clock() >= expires:
                    raise TimeoutError
                try:
                    opening = self.backend.open(role)
                except ProtocolRefusal as exc:
                    refusal = _active_refusal(exc.code, label, getattr(self.backend, "root", None))
                    if refusal:
                        exc.detail, exc.remedy = refusal
                        exc.args = (f"{exc.code}: {exc.detail}",)
                        # No opening exists to settle. Release before drawing so
                        # the final clear cannot erase or replace this refusal.
                        try:
                            self.panels.end(attempt)
                            deliver = getattr(surface, "draw_opening_refusal", None)
                            if callable(deliver):
                                deliver(exc)
                        except ProtocolRefusal as delivery_error:
                            if delivery_error.code != "cross_panel_unavailable":
                                raise
                        except (OSError, termios.error):
                            pass
                    raise
                channel = None
                diagnostic = None
                reason = []
                size_failure = None
                testimony = _Testimony()
                try:
                    leaf = self.backend.stage(opening)
                    descriptor = _descriptor(dict(v=5, enable_id=opening.enable_id, salt=token_bytes(16).hex(),
                                                  label_hint=label_hint, lan=list(lan),
                                                  ssh_launcher=ssh_launcher if transport["name"] == "ssh" else ""))
                    window = min(expires, self.clock() + 120)
                    with _waiting("route", window, expires, self.clock):
                        if surface.confirm_transport(role, json.loads(choice), window) is not True:
                            testimony.declined = True
                            raise missing_grant()
                    if self.clock() >= window:
                        raise _Expired("ceremony" if window == expires else "route", operation="route")
                    phase = "join" if role == "S" else "connect"
                    while True:
                        with _waiting(phase, window, expires, self.clock):
                            channel = connect(selected, window)
                        discard = getattr(channel, "discard_unanswered", None)
                        exchange = _Exchange(channel, expires, self.clock)
                        exchange.check(window, "connect")
                        if role == "S" and transport["name"] == "direct" and callable(discard):
                            # The first contribution is automatic. Keep the original
                            # pairing window for the next connection if this one stalls.
                            exchange.join_deadline = min(window, self.clock() + 5)
                        try:
                            self._compare_and_commit(exchange, role, opening, leaf, descriptor,
                                                     attempt, surface, label, address, tuple(allowlist), tuple(wake_list),
                                                     testimony, choice)
                            break
                        except (EOFError, ConnectionError, _Expired, ProtocolRefusal) as exc:
                            if (exchange.join_deadline is None or self.clock() >= window
                                    or isinstance(exc, ProtocolRefusal) and exc.code != "cross_pairing_protocol"):
                                raise
                            channel.close()
                            channel = None
                            discard()
                except _Expired as exc:
                    testimony.cause = "cross_pairing_timeout"
                    testimony.phase = exc.phase
                    testimony.operation = exc.operation
                    testimony.started = exc.started
                    if exc.diagnostic is not None:
                        diagnostic = _transport_diagnostic(exc.diagnostic)
                except TransportFailure as exc:
                    diagnostic = _transport_diagnostic(getattr(exc, "diagnostic", None))
                except (FloatiError, EOFError, OSError, KeyboardInterrupt) as exc:
                    # Outcome comes from settled local evidence, never from a channel exception. These causes
                    # are local and in this machine's own words. The peer is not told.
                    from .cross_pair_surface import ComparisonSizeRefusal, GrantSizeRefusal, TerminalSurface
                    if isinstance(exc, PairUnreached):
                        testimony.unreached = exc
                    if isinstance(exc, KeyboardInterrupt):
                        testimony.cause = "interrupted"
                    elif (isinstance(exc, FloatiError) and isinstance(exc.code, str)
                          and exc.code != "cross_pairing_timeout"):
                        testimony.cause = exc.code
                    if isinstance(exc, ComparisonSizeRefusal) and isinstance(surface, TerminalSurface):
                        size_failure = ((_GRANT_DETAIL, _GRANT_REMEDY) if isinstance(exc, GrantSizeRefusal)
                                        else (_SIZE_DETAIL, _SIZE_REMEDY))
                    if getattr(exc, "code", None) in _LOCAL_REASONS:
                        reason = [exc.detail, exc.remedy]
                finally:
                    if channel is not None:
                        try:
                            channel.close()
                        except OSError:
                            pass
                try:
                    result = self.backend.finish(opening)
                except (FloatiError, OSError) as exc:
                    result = outcome("unknown")
                    if testimony.cause is None and isinstance(exc, FloatiError):
                        testimony.cause = exc.code
                if testimony.mismatch:
                    testimony.cause = "cross_pairing_code_mismatch"
                ended_alone = (result.state == "absent" and testimony.cause != "interrupted"
                               and not testimony.declined)
                result = replace(result, diagnostic=diagnostic, peer_reported_commit=testimony.verified_final == "S",
                                 cause=testimony.cause, phase=testimony.phase, verified_final=testimony.verified_final,
                                 verified_pair_id=testimony.verified_pair_id, ended_alone=ended_alone)
                result, lines = _live_result(result, testimony, role, label, getattr(self.backend, "root", None),
                                             json.loads(choice))
                if result.state == "absent" and reason:
                    lines = [reason[0], *lines, reason[1]]
                try:
                    self.panels.end(attempt)
                    deliver = getattr(surface, "draw_result", None)
                    if callable(deliver):
                        deliver(lines, result, size_failure, label)
                    else:
                        surface.draw("\n".join(lines))
                except ProtocolRefusal as exc:
                    if exc.code != "cross_panel_unavailable":
                        raise
                except (OSError, termios.error):
                    # The terminal may have closed after local settlement.
                    pass
                return result
            finally:
                self.panels.end(attempt)

    def _compare_and_commit(self, exchange, role, opening, leaf, descriptor, attempt, surface,
                            label, address, allowlist, wake_list, testimony, choice):
        descriptor_hash = codes.descriptor_digest(descriptor)
        if role == "S":
            wire_id = token_bytes(16)
            own = codes.Contribution(leaf, descriptor_hash, token_bytes(32))
            exchange.send("commit", ceremony_id=wire_id.hex(), policy=_POLICY, commitment=codes.commitment(wire_id, own).hex())
            row = exchange.receive("contribute", "policy", "cert_der", "desc_digest", "nonce")
            if type(row["policy"]) is not int or row["policy"] != _POLICY:
                raise _protocol()
            peer = _contribution(row)
            # A valid contribution spends the one attempt, even if the
            # connection ends during any of the remaining steps.
            exchange.join_deadline = None
            exchange.send("open", **_opened(own))
        else:
            row = exchange.receive("commit", "ceremony_id", "policy", "commitment")
            if type(row["policy"]) is not int or row["policy"] != _POLICY:
                raise _protocol()
            wire_id = _hex(row["ceremony_id"], 16)
            commitment = _hex(row["commitment"], 32)
            own = codes.Contribution(leaf, descriptor_hash, token_bytes(32))
            exchange.send("contribute", policy=_POLICY, **_opened(own))
            peer = _contribution(exchange.receive("open", "cert_der", "desc_digest", "nonce"))
            if not compare_digest(commitment, codes.commitment(wire_id, peer)):
                raise _protocol()
        exchange.authenticate(role, leaf, peer.leaf)
        own_share = token_bytes(32)
        exchange.send("descriptor", desc=descriptor, share=own_share.hex())
        row = exchange.receive("descriptor", "desc", "share")
        peer_descriptor = _descriptor(row["desc"])
        if not compare_digest(peer.descriptor_digest, codes.descriptor_digest(peer_descriptor)):
            raise _protocol()
        if peer_descriptor["enable_id"] == opening.enable_id:
            raise ProtocolRefusal("cross_pairing_self", "This machine is the selected peer.")
        chosen = selected_target(json.loads(choice), role)
        if isinstance(chosen, SshTarget) and chosen.launcher != peer_descriptor["ssh_launcher"]:
            raise ProtocolRefusal("cross_pairing_launcher_mismatch", _LAUNCHER_DETAIL, _LAUNCHER_REMEDY)
        peer_share = _hex(row["share"], 32)
        if role == "S":
            derived = codes.comparisons(wire_id, own, peer)
            root = codes.gate_root(derived.t, own_share, peer_share)
        else:
            derived = codes.comparisons(wire_id, peer, own)
            root = codes.gate_root(derived.t, peer_share, own_share)
        self.backend.check_candidate(opening, derived.pair_id, label)

        expected = derived.code_b if role == "S" else derived.code_a
        allowlist, wake_list = codes.sorted_grant(allowlist, wake_list)
        accepted = None
        if role == "S" and json.loads(choice)["name"] == "direct":
            from .cross_attended import _endpoint_address
            accepted = exchange.channel.accepted_local_address()
            _endpoint_address(accepted, bound=True)
        deadline = exchange.deadline(180)
        surface.draw_transport_comparison(role, derived.tag, derived.display_a if role == "S" else None,
                                          panel_field(peer_descriptor["label_hint"]), json.loads(choice),
                                          allowlist, wake_list, accepted_address=accepted)
        enter = self.panels.single_entry(attempt, lambda value: codes.compare(value, expected, role))
        with _waiting("comparison", deadline, exchange.expires, self.clock):
            entered = surface.read_code(deadline)
        exchange.check(deadline, "comparison")
        if not enter(entered):
            testimony.mismatch = codes.comparison_bytes(entered, role) is not None
            raise ProtocolRefusal("cross_pairing_mismatch", "The comparison code did not match.")

        if role == "T":
            final_deadline = min(exchange.expires, deadline + 30)
            return_panel = getattr(surface, "return_panel", None)
            rendered = (return_panel(derived.tag, derived.code_b, final_deadline) if callable(return_panel)
                        else f"Return code {derived.code_b}\nNothing is paired yet.")
            self.panels.render_b(attempt, rendered)
            testimony.return_shown = True
            self._receive_final(exchange, "S", wire_id, derived, root, seconds=30, start_deadline=final_deadline)
            testimony.verified_final = "S"
            testimony.verified_pair_id = derived.pair_id
        saving = getattr(surface, "saving", None)
        if callable(saving):
            saving(role)
        exchange.check(exchange.expires)
        receipt = codes.receipt_digest(derived.t).hex()
        activation = Activation(opening.opening_id, wire_id.hex(), derived.pair_id, role, label, peer.leaf,
                                codes.canonical(peer_descriptor), receipt,
                                codes.grant_panel_digest(role, receipt, allowlist, wake_list),
                                allowlist, wake_list, sha256(leaf).hexdigest(), local_transport=choice)
        self.backend.activate(opening, activation, root, exchange.channel)
        output = FinalOutput(exchange.channel, activation, codes.confirmation(root, role, derived.t))
        self.backend.deposit_final(opening, output)
        flush_deadline = exchange.deadline()
        with _waiting("wire", flush_deadline, exchange.expires, self.clock):
            if not output.flush(flush_deadline):
                return
        if role == "S":
            saved_wait = getattr(surface, "saved_wait", None)
            if callable(saved_wait):
                saved_wait()
            self._receive_final(exchange, "T", wire_id, derived, root, seconds=10)
            testimony.verified_final = "T"
            testimony.verified_pair_id = derived.pair_id
            self.backend.observe(opening, activation)

    @staticmethod
    def _receive_final(exchange, role, wire_id, derived, root, *, seconds, start_deadline=None):
        field = "kc_" + role
        row = exchange.receive("final_" + role, "ceremony_id", "pair_id", field, seconds=seconds, start_deadline=start_deadline)
        if (row["ceremony_id"] != wire_id.hex() or row["pair_id"] != derived.pair_id
            or not compare_digest(_hex(row[field], 32), codes.confirmation(root, role, derived.t))):
            raise _protocol()
