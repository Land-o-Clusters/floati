"""Installed peer traffic below the closed gate: the journal providers and local flows.

The installed command reaches this only after `open_backend` has admitted the
store. Nothing here opens a socket or a listener. Pair material is a seam: the
installed default refuses until the pairing owner supplies its reader.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os

from .cross_authority import Capability
from .cross_journal import CrossJournal
from .cross_lan import JournalLanAuthority, LanTransport, StdioEndpoint
from .cross_lan_tls import TlsRuntime
from .cross_session import ReceiptStatus, receipt_status, send_outbound
from .errors import FloatiError, ProtocolRefusal
from .framing import decode_frames
from .quiet_window import NativeHost


_PAGES = 4096


class RefusingPairMaterial:
    """The installed pair-material seam until pairing supplies its reader."""

    def material(self, owner, activation):
        # The journal's own refusal for pair material it cannot verify.
        raise CrossJournal._pair_material_refusal()

    def prove(self, record, *, phase):
        return False


def _native_identity():
    try:
        return NativeHost().identity(os.getpid()) or None
    except (OSError, ValueError):
        return None


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class InstalledPeer:
    """One process's installed services for a cross-enabled root.

    `open_journal(**providers)` opens the root journal with the given traffic
    providers; the installed command binds it to the admitted store. `material`
    supplies `material(owner, activation)` and `prove(record, phase=)`.
    `senders()` names the local nodes that may send.
    """

    def __init__(self, open_journal, effects, material, *, senders, runtime=None, ssh_runtime=None):
        self.effects, self.material, self._senders = effects, material, senders
        self.journal = open_journal(
            authenticate_open=self._authenticate_open, authorize_local_send=self._authorize,
            dial_prerequisites=self._prerequisites, prove_pair_material=self._prove,
            verify_endpoint=self.verify_endpoint,
        )
        self.authority = JournalLanAuthority(self.journal, _native_identity)
        self.transport = LanTransport(self.authority, runtime or TlsRuntime.current(), ssh_runtime=ssh_runtime,
                                      pair_material=material.material)

    def _authenticate_open(self, proof, stream):
        return self.transport.authenticate_open(proof, stream)

    def _authorize(self, capability, sender):
        return (capability.writer == "L" and capability.verb in ("ask", "send") and bool(capability.pair_id)
                and isinstance(sender, str) and sender in set(self._senders()))

    @staticmethod
    def _prerequisites(capability, outbound):
        return capability.writer == "L" and capability.pair_id == outbound.get("pair_id")

    def _prove(self, record, *, phase):
        return self.material.prove(record, phase=phase) is True

    def verify_endpoint(self, record, owner):
        if owner is self.authority:
            return self.authority.observe(record)
        verify = getattr(self.effects, "verify_endpoint", None)
        return "pending" if verify is None else verify(record, owner)

    def start_stdio(self):
        """The SSH endpoint process registers itself before reading its pipes."""
        token = _native_identity()
        if not token:
            raise ProtocolRefusal("cross_endpoint_unproved", "The native endpoint process is unproved.")
        return StdioEndpoint(self.transport, self.journal, token, owner=self.effects)

    def serve_ingress(self, session):
        """The SSH endpoint's stream (`cross endpoint --stdio`): one owner, reachable through its own channel (R8.4).

        This process holds exactly one stream, from one pair, so a local reverse send for that
        pair (a reply on the SSH route, where this side holds no dial grant) rides it. A channel
        that cannot open refuses the stream (FLOATI-CROSS-SOCKET-PATH-1): served without it, the
        asker's ask would hold a stream whose replies have no owner and fall to the no-route row.
        """
        from .cross_channel import LocalChannel
        from .cross_session import StreamOwners, own_stream

        owners = StreamOwners()
        try:
            pair_id = decode_frames(session.opened.record_frame)[0]["pair_id"]
            channel = LocalChannel(self.journal.directory, owners, name=f"endpoint-{os.getpid()}", pair_id=pair_id)
            channel.open()
        except BaseException:
            session.close()  # own_stream closes the session it serves; refused before it, this does
            raise
        try:
            return own_stream(session, owners)
        finally:
            channel.close()

    def open_pair_window(self):
        return self.effects.open_pair_window()

    def send(self, capability, key, request, *, deadline, timestamp=None, hold_for_answer=None,
             hand_off=None, raise_dial_refusals=frozenset()) -> ReceiptStatus:
        """One local ask or send: allocate or reuse by key, dial, finish every page, read back.

        A retry with the same key reuses the original item and its sequence;
        the peer answers it from its own receipt, so nothing is published twice.
        `hold_for_answer` (a monotonic deadline) is the ask path's seam: a delivered
        ask keeps its session until the answer arrives or that deadline passes.
        `hand_off(record_id, sender)` (NET-CROSS-1f) is offered the allocated item
        before any dial: R8.4's channel to the owner of a live stream from this pair.
        A status it returns is the answer; None means no live stream, so this dials.
        A dial refusal whose code is in `raise_dial_refusals` is raised to the caller
        instead of being answered by the item's earlier receipt (an asker's capped re-dial).
        """
        sender = request["envelope_fields"]["sender_node"]
        allocation = self.journal.allocate_outbound(capability, key, request, timestamp or _now())
        record = allocation.record_id
        if allocation.status == "outcome_unknown" or allocation.outcome is not None:
            # A retired item resolves from its replay and is never dialled again.
            return self.receipt(record)
        if allocation.status not in ("committed", "existing"):
            return ReceiptStatus("UNKNOWN", record, code=allocation.code or "cross_publication_pending")
        if hand_off is not None:
            handed = hand_off(record, sender)
            if handed is not None:
                return handed
        page, scan = 0, None
        for _ in range(_PAGES):
            try:
                session = self.transport.dial(capability, record, sender, deadline)
            except (FloatiError, OSError, EOFError) as failure:
                if getattr(failure, "code", None) in raise_dial_refusals:
                    raise
                settled = self.receipt(record)
                if settled.outcome != "UNKNOWN":
                    return settled
                return ReceiptStatus("UNKNOWN", record, code=getattr(failure, "code", "cross_transport_unreachable"),
                                     detail=getattr(failure, "detail", None))
            status = send_outbound(session, capability, record, sender, deadline=deadline, page=page, scan_id=scan,
                                   hold_for_answer=hold_for_answer)
            if (status.code != "cross_reconcile_incomplete" or type(status.next_page) is not int
                    or status.next_page <= page):
                return status
            page, scan = status.next_page, status.scan_id
        return ReceiptStatus("UNKNOWN", record, code="cross_reconcile_incomplete")

    def receipt(self, record_id) -> ReceiptStatus:
        return receipt_status(self.journal, record_id)

    def prune_receiver(self, pair_id, direction, through):
        return self.journal.prune_receiver(Capability("L", pair_id, verb="prune"), direction, through)

    def prune_sender(self, pair_id, direction, through):
        return self.journal.prune_sender(Capability("L", pair_id, verb="prune"), direction, through)
