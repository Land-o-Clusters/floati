"""Local, role-bound transport selection recorded by attended pairing."""
from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv6Address
import re

from .cross_ssh import SshTarget, valid_host
from .errors import ProtocolRefusal


def missing_grant():
    # The static REM-2 remedy (seat 80, OPUS-RULED); the CLI keeps the no-route rows for this code.
    return ProtocolRefusal("cross_transport_grant_unproved", "Pair again and choose the transport in your terminal.",
                           "Send it again while the other machine is connected to this one.")


DIAL_FAILURES = frozenset({
    "cross_transport_unreachable", "cross_transport_ssh_failed", "cross_peer_silent_close",
    "cross_pin_mismatch", "cross_tls_handshake_failed", "cross_runtime_unsupported",
    "cross_gate_exhausted", "cross_gate_ownership_unproved", "cross_transport_grant_unproved",
    "cross_lan_session_limit", "cross_lan_address_invalid",
})


def validate_dial_outcome(row):
    from .cross_coordinates import MAX_INTEGER
    from .cross_pair import Diagnostic

    fields = {"id", "kind", "schema_version", "enable_id", "enable_generation", "direction", "pair_id",
              "outbound_id", "envelope_id", "envelope_digest", "delivery_seq", "outcome", "code"}
    invalid = ProtocolRefusal("cross_transport_receipt_invalid", "The local transport outcome is unproved.")
    if row.get("outcome") == "UNKNOWN":
        fields.add("attempt_id")
        attempt = row.get("attempt_id")
        if (not isinstance(attempt, str) or not re.fullmatch(r"cross-local-dial-[0-9a-f]{32}", attempt)
            or row.get("id") != attempt + "-outcome" or row.get("code") not in DIAL_FAILURES):
            raise invalid
    elif (row.get("outcome") != "refused_before_dial" or row.get("code") != "cross_transport_grant_unproved"
          or not re.fullmatch(r"cross-dial-refused-[0-9a-f]{32}", str(row.get("id")))):
        raise invalid
    if "diagnostic" in row:
        fields.add("diagnostic")
        diagnostic = row["diagnostic"]
        if (row.get("code") != "cross_transport_ssh_failed" or not isinstance(diagnostic, dict)
            or set(diagnostic) != {"class", "exit_status", "signal"}):
            raise invalid
        Diagnostic(diagnostic["class"], diagnostic["exit_status"], diagnostic["signal"])
    if (set(row) != fields or row["kind"] != "remote_transport_attempt" or type(row["schema_version"]) is not int
        or row["schema_version"] != 2 or row["direction"] not in ("S-to-T", "T-to-S")
        or any(type(row[key]) is not int or not 1 <= row[key] <= MAX_INTEGER for key in ("delivery_seq", "enable_generation"))
        or any(not isinstance(row[key], str) or not re.fullmatch(r"[0-9a-f]{32}", row[key]) for key in ("enable_id", "pair_id"))
        or not re.fullmatch(r"[0-9a-f]{64}", str(row["envelope_digest"]))
        or not re.fullmatch(r"renv-[0-9a-f]{32}", str(row["envelope_id"]))
        or not isinstance(row["outbound_id"], str) or not row["outbound_id"]):
        raise invalid


@dataclass(frozen=True, repr=False)
class DirectTarget:
    host: str
    port: int

    def __post_init__(self):
        literal = self.host[1:-1] if isinstance(self.host, str) and self.host.startswith("[") and self.host.endswith("]") else None
        if literal is not None:
            try:
                address = IPv6Address(literal)
            except ValueError:
                raise missing_grant() from None
            if address.is_unspecified or not re.fullmatch(r"[0-9a-fA-F:.]+(?:%[a-zA-Z0-9._-]+)?", literal):
                raise missing_grant()
        elif not valid_host(self.host) or self.host == "0.0.0.0":
            raise missing_grant()
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise missing_grant()


@dataclass(frozen=True, repr=False)
class DirectBind:
    host: str
    port: int

    def __post_init__(self):
        from .cross_attended import endpoint_bind_spec
        host = self.host
        if type(host) is str and host.startswith("[") and host.endswith("]"):
            host = host[1:-1]
            if ":" not in host:
                raise missing_grant()
        endpoint_bind_spec({"host": host, "port": self.port})


@dataclass(frozen=True)
class SshRelay:
    """The showing operator selected a local pairing window, with no outbound SSH target."""


def selected_target(selection, role):
    """Showing SSH peers only receive on the selected route. They cannot start SSH."""
    if not isinstance(selection, dict) or role not in ("S", "T"):
        raise missing_grant()
    name = selection.get("name")
    if name == "direct" and set(selection) == {"name", "address"}:
        address = selection["address"]
        if type(address) is not str or len(address) > 261:
            raise missing_grant()
        match = re.fullmatch(r"(\[[^\[\]]+\]|[^:\[\]]+):([0-9]{1,5})", address, re.ASCII)
        if match is None:
            raise missing_grant()
        target_type = DirectBind if role == "S" else DirectTarget
        return target_type(match[1], int(match[2]))
    if name != "ssh":
        raise missing_grant()
    if role == "S" and selection == {"name": "ssh", "mode": "relay"}:
        return SshRelay()
    if role != "T" or selection.get("mode") not in ("strict", "delegated"):
        raise missing_grant()
    fields = {"name", "mode", "user", "host", "port", "launcher"}
    delegated = selection["mode"] == "delegated"
    if set(selection) != (fields | {"alias"} if delegated else fields) or (delegated and not selection["alias"]):
        raise missing_grant()
    return SshTarget(selection["user"], selection["host"], selection["port"], selection["launcher"],
                     selection.get("alias"))


def grant_target(activation):
    if activation.get("schema_version") != 2:
        raise missing_grant()
    target = selected_target(activation.get("transport"), activation.get("role"))
    if isinstance(target, SshTarget) and activation["peer_descriptor"].get("ssh_launcher") != target.launcher:
        raise missing_grant()
    return target


def receives_only(activation):
    """True when this machine's recorded transport only receives from the peer: it has no dial route at all."""
    try:
        return isinstance(grant_target(activation), (DirectBind, SshRelay))
    except ProtocolRefusal:
        return False


@dataclass(frozen=True, repr=False)
class TransportGrant:
    enable_id: str
    generation: int
    pair_id: str
    ceremony_token: str
    role: str
    name: str
    target: DirectTarget | DirectBind | SshTarget | SshRelay

    @classmethod
    def from_activation(cls, record):
        from .cross_records import validate_pair_activation
        from .cross_coordinates import semantic

        if record.get("schema_version") != 2:
            raise missing_grant()
        body = semantic(record)
        validate_pair_activation(body)
        return cls(body["enable_id"], body["enable_generation"], body["pair_id"], body["ceremony_token"],
                   body["role"], body["transport"]["name"], grant_target(body))

    def matches(self, pair):
        return (self.enable_id, self.generation, self.pair_id, self.ceremony_token, self.role) == (
            pair.owner.enable_id, pair.owner.enable_generation, pair.owner.pair_id, pair.owner.ceremony_token, pair.role)
