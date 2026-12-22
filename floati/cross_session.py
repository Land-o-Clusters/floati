"""Application receipts on the transport's privately owned authenticated stream."""

from __future__ import annotations

import re
import socket
import ssl
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from time import monotonic

from .cross_coordinates import MAX_INTEGER, digest, enc, envelope_id, semantic
from .cross_delivery import charge_ingress, ingress_budget, sender_receipt, validate_sender_replay
from .cross_journal import CrossJournal
from .cross_lan import JournalLanAuthority, LanSession
from .cross_reserve import completion_id, delivery_key
from .errors import FloatiError, ProtocolRefusal
from .framing import decode_frames, encode_frame
from .ids import uuid7_hex
from .inbound_hold import envelope_digest as hold_digest
from .session_identity import IDENTIFIER_PATTERN


_COORDS = ("pair_id", "direction", "delivery_seq", "envelope_id", "envelope_digest")
_SCOPE = ("enable_id", "enable_generation", "pair_id")
_HEADER = {"pair_id", "direction", "frontier", "checkpoint_digest"}
_PAGE = {"page", "last", "receipted", "outstanding"}
_ENVELOPE = {
    "v", "pair_id", "direction", "seq", "envelope_id", "message_class", "kind",
    "sender_node", "recipient_node", "reply_to", "repo", "sha", "doc", "note", "sender_timestamp",
}
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_WIRE_ID = re.compile(r"renv-[0-9a-f]{32}\Z")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\Z")
_TRANSIENT = {
    "cross_rate_limited", "cross_storage_cap", "cross_storage_low", "remote_below_frontier",
    "remote_envelope_conflict", "cross_disabled", "cross_anchor_behind",
}
_PAGE_SIZE = 256
_OPEN_GAPS = 1024


@dataclass(frozen=True)
class ReceiptStatus:
    outcome: str
    record_id: str | None = None
    receipt_id: str | None = None
    code: str | None = None
    scan_id: str | None = None
    next_page: int | None = None
    # The raised failure's own words, kept for the one result row whose remedy is that detail.
    detail: str | None = field(default=None, compare=False)


def _refuse(code="cross_frame_refused"):
    return ProtocolRefusal(code, "The authenticated application frame could not be accepted.")


def _number(value, minimum=0):
    return type(value) is int and minimum <= value <= MAX_INTEGER


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _exact(frame, keys):
    if not isinstance(frame, dict) or frame.keys() != keys:
        raise _refuse()


def _pick(value, keys):
    return {key: value[key] for key in keys}


def _frontier(frontier, checkpoint_digest):
    if not _number(frontier) or (checkpoint_digest is not None if frontier == 0
                                 else not _matches(_DIGEST, checkpoint_digest)):
        raise _refuse()


def _scan_start(header):
    return digest(enc(b"floati-reconcile-start-v6"), enc(encode_frame(header)[:-1]))


def _scan_step(previous, page):
    return digest(enc(b"floati-reconcile-page-v6"), enc(bytes.fromhex(previous)), enc(encode_frame(page)[:-1]))


def _publish(publish, row):
    result = publish(row)
    if result.status not in {"committed", "existing"}:
        raise _refuse(result.code or "cross_publication_pending")


def _id(kind, evidence):
    return kind + "-" + digest(encode_frame(evidence))


def _scoped(records, scope, direction):
    return [row for row in records if row.get("direction") == direction
            and all(row.get(key) == scope[key] for key in _SCOPE)]


def _latest(rows, kind):
    return next((row for row in reversed(rows) if row["kind"] == kind), None)


def _blocked(rows):
    if any(row["kind"] == "remote_session_refused" and row.get("code") == "cross_delivery_history_lost" for row in rows):
        raise _refuse("cross_delivery_history_lost")


class _Consumer:
    def __init__(self, session):
        if type(session) is not LanSession:
            raise _refuse("cross_stream_owner_invalid")
        # The stream's owner is the root journal itself, or the installed
        # authority holding exactly one root journal.
        owner = session._transport._authority
        journal = owner.journal if type(owner) is JournalLanAuthority else owner
        if not isinstance(journal, CrossJournal):
            raise _refuse("cross_stream_owner_invalid")
        self.session = session
        self.journal = journal
        self.open, = decode_frames(session.opened.record_frame)
        self.scope = _pick(self.open, _SCOPE)
        self.dialler = self.open["local_side"] == "dialler"
        direction = self.open["direction"]
        reverse = "T-to-S" if direction == "S-to-T" else "S-to-T"
        self.incoming, self.outgoing = (reverse, direction) if self.dialler else (direction, reverse)
        self.hello = {"t": "hello", "v": 6, "pair_id": self.open["pair_id"], "role": direction[0]}
        self.permit = None
        self.offered = False
        # This side's own direction (R6.7: one inventory page and one response per direction per session).
        self.offered_out = False
        self.permit_out = None
        # Receipts this side sent and the peer has yet to acknowledge: a dialler holds its bye for them.
        self.unacked = set()

    def read(self, deadline):
        wire = self.session._receive_frame(deadline)
        try:
            frame, = decode_frames(wire + b"\n")
            if not isinstance(frame, dict) or encode_frame(frame)[:-1] != wire:
                raise _refuse()
        except (ValueError, RecursionError) as exc:
            raise _refuse() from exc
        return frame

    def send(self, frame, deadline):
        self.session._send_frame(encode_frame(frame)[:-1], deadline)

    def begin(self, deadline):
        with self.journal.ingress_frame(self.session.opened, "admission"):
            pass
        if self.dialler:
            self.send(self.hello, deadline)
        else:
            hello = self.read(deadline)
            if type(hello.get("v")) is not int or hello != self.hello:
                raise _refuse()

    def coordinate(self, frame, direction):
        if frame.get("pair_id") != self.scope["pair_id"] or frame.get("direction") != direction:
            raise _refuse()

    def _history_lost(self, publish, direction, evidence):
        row = dict(self.scope, direction=direction, evidence=evidence, code="cross_delivery_history_lost",
                   kind="remote_session_refused", schema_version=1)
        _publish(publish, dict(row, id=_id("cross-history-lost", row)))
        raise _refuse("cross_delivery_history_lost")

    def inventory(self, frame):
        _exact(frame, {"t", "phase", "scan_id"} | _HEADER | _PAGE)
        self.coordinate(frame, self.incoming)
        if self.offered or frame["phase"] != "inventory":
            raise _refuse()
        self.offered = True
        header, page = _pick(frame, _HEADER), _pick(frame, _PAGE)
        _frontier(header["frontier"], header["checkpoint_digest"])
        number, last, scan_id = page["page"], page["last"], frame["scan_id"]
        if not _number(number) or type(last) is not bool or not _matches(_DIGEST, scan_id):
            raise _refuse()
        sequences = []
        for entries in (page["receipted"], page["outstanding"]):
            if not isinstance(entries, list) or len(entries) > _PAGE_SIZE:
                raise _refuse()
            previous = 0
            for entry in entries:
                if (not isinstance(entry, list) or len(entry) != 2 or not _number(entry[0], 1)
                    or entry[0] <= previous or not _matches(_DIGEST, entry[1])):
                    raise _refuse()
                previous = entry[0]
                sequences.append(previous)
        if (len(set(sequences)) != len(sequences) or len(sequences) > _PAGE_SIZE
            or (not last and len(sequences) != _PAGE_SIZE) or (number and not sequences)):
            raise _refuse()

        with self.journal.ingress_frame(self.session.opened, "reconcile") as (journal_id, records, _, publish):
            scoped = _scoped(records, self.scope, self.incoming)
            _blocked(scoped)
            retirement = _latest([row for row in records if row.get("pair_id") == self.scope["pair_id"]
                                  and row.get("direction") == self.incoming], "cross_prune_checkpoint")
            frontier = retirement["frontier"] if retirement else 0
            checkpoint_digest = retirement["checkpoint_digest"] if retirement else None
            progress = _latest(scoped, "remote_reconcile_progress")
            page_digest = digest(encode_frame(page))
            if (progress and not progress["last"] and progress["scan_id"] == scan_id
                and progress["page"] == number):
                if progress["header"] != header or progress["page_digest"] != page_digest or last:
                    raise _refuse()
                return dict(t="reconcile", phase="continue", pair_id=frame["pair_id"], direction=self.incoming,
                            scan_id=scan_id, next_page=number + 1)

            chain, outstanding = _scan_start(header), len(page["outstanding"])
            if number:
                if (progress is None or progress["last"] or progress["scan_id"] != scan_id
                    or progress["page"] + 1 != number or progress["header"] != header
                    or min(sequences) <= progress["largest"]):
                    raise _refuse()
                chain = progress["chain"]
                outstanding += progress["outstanding"]
            chain = _scan_step(chain, page)
            if outstanding > _PAGE_SIZE or (last and chain != scan_id):
                raise _refuse()
            if header["frontier"] > frontier or (header["frontier"] == frontier
                                                 and header["checkpoint_digest"] != checkpoint_digest):
                self._history_lost(publish, self.incoming, header)
            witnesses = {row["delivery_seq"]: row["receipt_digest"] for row in scoped if row["kind"] == "remote_inbound"}
            exceptions = {}
            if retirement:
                for sequence, envelope, _, result in retirement["exceptions"]:
                    _, witness = sender_receipt(dict(self.scope, direction=self.incoming, delivery_seq=sequence,
                                                    envelope_digest=envelope), result)
                    exceptions[sequence] = witness
            for sequence, witness in page["receipted"]:
                if (sequence > frontier or sequence in exceptions) and witness != (witnesses | exceptions).get(sequence):
                    self._history_lost(publish, self.incoming, {"seq": sequence, "receipt_digest": witness})
            if not last or number or progress is not None:
                row = dict(self.scope, direction=self.incoming, kind="remote_reconcile_progress", schema_version=1,
                           header=header, scan_id=scan_id, chain=chain, page=number, page_digest=page_digest,
                           largest=max(sequences, default=0), outstanding=outstanding, last=last)
                # Include the current scan predecessor, so A -> B -> A actually replaces B.
                identifier = _id("cross-reconcile-progress", [row, progress["id"] if progress else None])
                _publish(publish, dict(row, id=identifier))
            reply = dict(t="reconcile", pair_id=frame["pair_id"], direction=self.incoming, scan_id=scan_id)
            if not last:
                return dict(reply, phase="continue", next_page=number + 1)
            self.permit = journal_id, records[-1]["seq"], digest(encode_frame(records[-1]))
            return dict(reply, phase="checked", state="pruned" if frontier else "current",
                        frontier=frontier, checkpoint_digest=checkpoint_digest)

    def envelope(self, frame):
        _exact(frame, {"t", "envelope", "envelope_digest"})
        envelope = frame["envelope"]
        _exact(envelope, _ENVELOPE)
        self.coordinate(envelope, self.incoming)
        sequence = envelope["seq"]
        encoded = encode_frame(envelope)[:-1]
        wire_digest = digest(enc(b"floati-remote-envelope-v5"), enc(encoded))
        if (self.permit is None or not _number(sequence, 1) or type(envelope["v"]) is not int or envelope["v"] != 5
            or envelope["envelope_id"] != envelope_id(envelope["pair_id"], self.incoming, sequence)
            or wire_digest != frame["envelope_digest"]):
            raise _refuse()
        with self.journal.ingress_frame(self.session.opened, "envelope") as (journal_id, records, activation, publish):
            self.check_permit(journal_id, records)
            scoped = _scoped(records, self.scope, self.incoming)
            _blocked(scoped)
            prior = next((row for row in scoped if row["kind"] == "remote_inbound"
                          and row["delivery_seq"] == sequence), None)
            if prior is not None:
                if prior["envelope_digest"] != wire_digest:
                    return self.refusal("remote_envelope_conflict", sequence)
                self.unacked.add(sequence)
                return _receipt_frame(prior)
            frontier = max((row["frontier"] for row in records if row["kind"] == "cross_prune_checkpoint"
                            and row["pair_id"] == envelope["pair_id"] and row["direction"] == self.incoming), default=0)
            if sequence <= frontier:
                return self.refusal("remote_below_frontier", sequence)
            received_sequences = {row["delivery_seq"] for row in scoped if row["kind"] == "remote_inbound"
                                  and _number(row.get("delivery_seq"), frontier + 1)}
            received_sequences.add(sequence)
            if max(received_sequences) - frontier - len(received_sequences) > _OPEN_GAPS:
                return self.refusal("cross_rate_limited", sequence)
            now = datetime.now(timezone.utc)
            budget = charge_ingress(ingress_budget(records, envelope["pair_id"]), int(now.timestamp() * 1000))
            if budget is None:
                return self.refusal("cross_rate_limited", sequence)
            row = dict(self.scope, direction=self.incoming, delivery_seq=sequence, envelope_id=envelope["envelope_id"],
                       envelope_digest=wire_digest, kind="remote_inbound", schema_version=1, ingress_budget=budget)
            refusal = _envelope_refusal(envelope, encoded, activation, records, self.scope, self.outgoing)
            if refusal:
                result = {"refused": {"code": refusal}}
            else:
                message_id = "rmsg-" + uuid7_hex()
                result = {"accepted": {"record_id": message_id}}
                received = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
                row.update(local_message_id=message_id, envelope=envelope, received_at=received,
                           recipient=envelope["recipient_node"], peer_label_at_commit=activation["label"])
                projection = dict(v=5, id=message_id, tenant_id=self.journal.directory.parent.name,
                                  timestamp=received, kind="remote_message", recipient=row["recipient"],
                                  sender=f"peer:{activation['label']}/{envelope['sender_node']}", seq=sequence,
                                  pair_id=row["pair_id"], direction=self.incoming, envelope_digest=wire_digest)
                row["hold_digest"] = hold_digest(projection)
            body, witness = sender_receipt(row, result)
            row.update(id=f"remote-inbound-{row['enable_id']}-{row['envelope_id']}", receipt_body=body,
                       receipt_id=body["receipt_id"], receipt_digest=witness)
            try:
                _publish(publish, row)
            except ProtocolRefusal as refusal:
                if refusal.code in {"cross_reserve_protected", "cross_data_cap", "cross_storage_cap"}:
                    return self.refusal("cross_storage_cap", sequence)
                raise
            self.unacked.add(sequence)
            return _receipt_frame(row)

    def check_permit(self, journal_id, records):
        if self.permit is None:
            raise _refuse()
        baseline, position, head = self.permit
        if (journal_id != baseline or len(records) < position
            or digest(encode_frame(records[position - 1])) != head):
            raise _refuse("cross_delivery_history_lost")

    def refusal(self, code, sequence):
        return dict(t="refusal", code=code, pair_id=self.scope["pair_id"], direction=self.incoming, seq=sequence)

    def acknowledge(self, frame):
        _exact(frame, {"t", "pair_id", "direction", "seq", "receipt_id", "receipt_digest"})
        self.coordinate(frame, self.incoming)
        if not _number(frame["seq"], 1) or self.permit is None:
            raise _refuse()
        with self.journal.ingress_frame(self.session.opened, "receipt_ack") as (journal_id, records, _, publish):
            self.check_permit(journal_id, records)
            scoped = _scoped(records, self.scope, self.incoming)
            matches = [row for row in scoped if row["kind"] == "remote_inbound" and row["delivery_seq"] == frame["seq"]]
            if len(matches) != 1:
                raise _refuse()
            inbound, = matches
            keys = {"receipt_id", "receipt_digest"}
            if _pick(inbound, keys) != _pick(frame, keys):
                raise _refuse()
            kind = "remote_receipt_confirmed"
            body = _pick(inbound, set(_SCOPE) | {"direction", "delivery_seq", "envelope_digest"} | keys)
            _publish(publish, dict(body, kind=kind, schema_version=2, inbound_id=inbound["id"],
                                   id=completion_id(delivery_key(inbound["id"]), kind)))
        self.unacked.discard(frame["seq"])

    def receipt(self, frame, outbound):
        _exact(frame, {"t", "body", "receipt_digest"})
        body = frame["body"]
        if not isinstance(body, dict) or "result" not in body:
            raise _refuse()
        expected, witness = sender_receipt(outbound, body["result"])
        if not _number(body.get("seq"), 1) or type(body.get("v")) is not int or body != expected or frame["receipt_digest"] != witness:
            raise _refuse()
        with self.journal.ingress_frame(self.session.opened, "receipt") as (_, records, _, publish):
            scoped = _scoped(records, self.scope, self.outgoing)
            _blocked(scoped)
            coordinates = _pick(outbound, _COORDS)
            if not any(row["kind"] == "remote_outbound" and row["id"] == outbound["id"] for row in scoped) or not any(
                row["kind"] == "remote_attempt" and row.get("open_id") == self.open["id"]
                and _pick(row, _COORDS) == coordinates for row in scoped
            ):
                raise _refuse()
            row = dict(self.scope, **{key: val for key, val in coordinates.items() if key != "pair_id"})
            row.update(id="cross-peer-receipt-" + outbound["id"], kind="remote_peer_receipt", schema_version=1,
                       outbound_id=outbound["id"], wire_seq=body["seq"], receipt_body=body,
                       receipt_id=body["receipt_id"], receipt_digest=witness)
            _publish(publish, row)
        return dict(t="receipt_ack", **_pick(body, {"pair_id", "direction", "seq", "receipt_id"}), receipt_digest=witness)

    def dispatch(self, frame, deadline):
        kind = frame.get("t")
        if kind == "reconcile":
            self.send(self.inventory(frame), deadline)
        elif kind == "envelope":
            self.send(self.envelope(frame), deadline)
        elif kind == "receipt_ack":
            self.acknowledge(frame)
        elif kind == "unpair_notice":
            _exact(frame, {"t", "pair_id"})
            if frame["pair_id"] != self.scope["pair_id"]:
                raise _refuse()
            with self.journal.ingress_frame(self.session.opened, "notice") as (_, _, _, publish):
                row = dict(self.scope, kind="remote_unpair_notice_received", schema_version=1)
                _publish(publish, dict(row, id=_id("cross-unpair-notice", row)))
        else:
            raise _refuse()


def _receipt_frame(row):
    return dict(t="receipt", body=row["receipt_body"], receipt_digest=row["receipt_digest"])


def _envelope_refusal(envelope, encoded, activation, records, scope, outgoing):
    if (len(encoded) > 32768 or not isinstance(envelope["note"], str) or len(envelope["note"].encode("utf-8")) > 16384
        or not all(_matches(IDENTIFIER_PATTERN, envelope[key]) for key in ("sender_node", "recipient_node"))
        or not all(envelope[key] is None or isinstance(envelope[key], str) for key in ("repo", "sha", "doc"))
        or envelope["message_class"] not in ("normal", "fyi")
        or not _matches(_TIME, envelope["sender_timestamp"])):
        return "cross_envelope_invalid"
    try:
        datetime.fromisoformat(envelope["sender_timestamp"][:-1])
    except ValueError:
        return "cross_envelope_invalid"
    kind, reply = envelope["kind"], envelope["reply_to"]
    if kind in ("ask_answer", "ask_decline"):
        if not _matches(_WIRE_ID, reply):
            return "cross_envelope_invalid"
        if not any(row["kind"] == "remote_outbound" and row["envelope_id"] == reply
                   and row["envelope"]["kind"] == "ask_question"
                   and row["envelope"]["sender_node"] == envelope["recipient_node"]
                   and row["envelope"]["recipient_node"] == envelope["sender_node"]
                   for row in _scoped(records, scope, outgoing)):
            return "cross_answer_uncorrelated"
    elif kind not in ("message", "ask_question") or reply is not None:
        return "cross_envelope_invalid"
    if envelope["recipient_node"] not in activation["allowlist"]:
        return "cross_node_not_allowed"
    return None


def serve_ingress(session: LanSession) -> ReceiptStatus:
    """Serve only the authenticated stream owned by this local endpoint."""
    return _serve(_Consumer(session), monotonic() + 1800)


def _serve(consumer, deadline):
    try:
        consumer.begin(deadline)
        while True:
            frame = consumer.read(deadline)
            if frame.get("t") == "bye":
                _exact(frame, {"t"})
                return ReceiptStatus("closed")
            consumer.dispatch(frame, deadline)
    except (FloatiError, EOFError, OSError) as failure:
        return ReceiptStatus("UNKNOWN", code=getattr(failure, "code", "cross_stream_interrupted"))
    finally:
        consumer.session.close()


class _Request:
    """One local request waiting for an owner, answered exactly once."""

    def __init__(self, caller, record_id, sender):
        self.args, self.status, self.done = (caller, record_id, sender), None, threading.Event()

    def settle(self, status):
        if not self.done.is_set():
            self.status = status
            self.done.set()


class _Slot:
    """An owner's queue and its wake: the only way a local request reaches its stream."""

    def __init__(self, consumer):
        self.consumer, self.queue = consumer, []
        self.wake, self._waker = socket.socketpair()

    def take(self):
        return self.queue.pop(0) if self.queue else None

    def drain(self):
        self.wake.setblocking(False)
        try:
            while self.wake.recv(64):
                pass
        except BlockingIOError:
            pass

    def poke(self):
        try:
            self._waker.send(b"w")
        except OSError:
            pass

    def close(self):
        self.wake.close()
        self._waker.close()


class StreamOwners:
    """R8.4's hand-off: a local request rides the live accepted stream from its pair, through that stream's owner.

    `submit` waits for an owner of the pair until its deadline. With none, it answers at once
    with `cross_stream_owner_invalid`, so the caller dials instead.
    """

    def __init__(self):
        self._lock = threading.Condition()
        self._slots = []

    def _attach(self, consumer):
        """A request may queue as soon as its owner exists, before hello, so the owner finds it at its first look."""
        slot = _Slot(consumer)
        with self._lock:
            self._slots.append(slot)
            self._lock.notify_all()
        return slot

    def _detach(self, slot, status):
        with self._lock:
            self._slots.remove(slot)
            waiting, slot.queue = slot.queue, []
        for request in waiting:
            request.settle(ReceiptStatus("UNKNOWN", request.args[1], code=status))
        slot.close()

    def wake_all(self):
        """A stop reaches every owner waiting on its stream."""
        with self._lock:
            slots = list(self._slots)
        for slot in slots:
            slot.poke()

    def submit(self, caller, record_id, sender, *, deadline):
        request = _Request(caller, record_id, sender)
        with self._lock:
            slot = None
            while slot is None:
                slot = next((slot for slot in self._slots if slot.consumer.scope["pair_id"] == caller.pair_id), None)
                if slot is None and not self._lock.wait(max(0.0, deadline - monotonic())):
                    return ReceiptStatus("UNKNOWN", record_id, code="cross_stream_owner_invalid")
            slot.queue.append(request)
        slot.poke()
        if not request.done.wait(max(0.0, deadline - monotonic())):
            with self._lock:
                if request in slot.queue:
                    slot.queue.remove(request)
                    return ReceiptStatus("UNKNOWN", record_id, code="cross_stream_owner_invalid")
            request.done.wait(max(0.0, deadline - monotonic()))
            if not request.done.is_set():
                return receipt_status(slot.consumer.journal, record_id)
        return request.status


def own_stream(session, owners, stop=None, *, deadline=None):
    """The listener's one owner of an accepted stream: it serves every frame and runs local requests.

    One thread reads and writes the stream, because TlsStream drives a single SSLObject. It
    waits on the stream and on its wake from `owners`, so a local request rides the live open
    between frames (R8.4). A request settles exactly once. Stop ends the stream after the frame
    in hand, so a deposited envelope leaves whole or not at all.
    """
    consumer = _Consumer(session)
    deadline = monotonic() + 1800 if deadline is None else deadline
    slot = owners._attach(consumer)
    exchange = request = None
    cause = "cross_stream_interrupted"
    try:
        consumer.begin(deadline)
        last = monotonic()
        reconciling = True
        while True:
            if exchange is not None and exchange.status is not None:
                if request is not None:
                    request.settle(exchange.status)
                exchange = request = None
            if stop is not None and stop.is_set():
                return ReceiptStatus("stopped")
            if exchange is None:
                request = slot.take()
                if request is not None:
                    exchange = _Exchange(consumer, *request.args)
                elif reconciling and not consumer.offered_out:
                    # R6.7 (l.1691): the barrier runs for each sending direction, independent of who
                    # dialled, so a session the peer opened also returns its frontier for this side's sends.
                    exchange = _Exchange(consumer, None, None, None)
                reconciling = False
                if exchange is not None:
                    try:
                        exchange.prepare()
                    except (FloatiError, OSError) as failure:
                        # Nothing was sent: any request is answered and the stream serves on.
                        if request is not None:
                            request.settle(exchange.fail(failure))
                        exchange = request = None
                        continue
                    exchange.offer(deadline)
            waited = session.wait_readable(min(deadline, last + _FRAME_GAP), slot.wake)
            if waited == "wake":
                slot.drain()
                continue
            if waited == "timeout":
                raise TimeoutError("the peer's next frame did not arrive in time")
            frame = consumer.read(deadline)
            last = monotonic()
            if frame.get("t") == "bye":
                _exact(frame, {"t"})
                return ReceiptStatus("closed")
            if exchange is not None and exchange.owns(frame):
                exchange.handle(frame, deadline)
                continue
            consumer.dispatch(frame, deadline)
    except (FloatiError, EOFError, OSError) as failure:
        cause = getattr(failure, "code", cause)
        if exchange is not None and request is not None:
            request.settle(exchange.fail(failure))
        return ReceiptStatus("UNKNOWN", code=cause)
    finally:
        if exchange is not None and request is not None:
            request.settle(exchange.fail(EOFError()))
        owners._detach(slot, "cross_stream_owner_invalid")
        session.close()


def _inventory_pages(consumer, rows):
    prior = _latest(rows, "remote_reconcile_frontier")
    header = dict(consumer.scope, direction=consumer.outgoing, frontier=prior["frontier"] if prior else 0,
                  checkpoint_digest=prior["checkpoint_digest"] if prior else None)
    header = _pick(header, _HEADER)
    receipts = {row["delivery_seq"]: row["receipt_digest"] for row in rows if row["kind"] == "remote_peer_receipt"}
    outstanding = {row["delivery_seq"]: row["envelope_digest"] for row in rows if row["kind"] == "remote_outbound"
                   and row["delivery_seq"] not in receipts}
    if len(outstanding) > _PAGE_SIZE:
        raise _refuse("cross_rate_limited")
    sequences = sorted(receipts.keys() | outstanding.keys())
    offsets = range(0, len(sequences) or 1, _PAGE_SIZE)
    pages = []
    chain = _scan_start(header)
    for index, offset in enumerate(offsets):
        numbers = sequences[offset:offset + _PAGE_SIZE]
        page = dict(page=index, last=index + 1 == len(offsets),
                    receipted=[[n, receipts[n]] for n in numbers if n in receipts],
                    outstanding=[[n, outstanding[n]] for n in numbers if n in outstanding])
        chain = _scan_step(chain, page)
        pages.append(page)
    return header, pages, chain


_FRAME_GAP = 10  # Section 3.6.1: each header arrives within 10 s of the previous frame.


class _Exchange:
    """One local ask or send on a stream: an inventory page, its checked reply, one deposit, its receipt.

    Section 3.6.1 makes a stream bidirectional and R6.7 runs the barrier per sending direction, so the
    frames answering this exchange travel in its outgoing direction (R5.9) and every other frame goes
    to its I row (R7.5, R6.6). The deposit stays under the journal's stop fence (R8.4).
    """

    def __init__(self, consumer, caller, record_id, sender, *, page=0, scan_id=None):
        self.consumer, self.caller, self.record_id, self.sender = consumer, caller, record_id, sender
        self.page, self.scan_id = page, scan_id
        self.authorized = self.offered = False
        self.checking, self.status, self.outbound = True, None, None

    def prepare(self):
        """Authorize and select the exact intent, or (record_id None) only reconcile this side's direction."""
        consumer, journal = self.consumer, self.consumer.journal
        outbound = None
        with journal.ingress_frame(consumer.session.opened, "reconcile") as (_, records, _, _):
            scoped = _scoped(records, consumer.scope, consumer.outgoing)
            _blocked(scoped)
            if self.record_id is not None:
                outbound = journal._local_dial_source(self.caller, self.sender, self.record_id, records)
                if (outbound["direction"] != consumer.outgoing
                    or any(outbound[key] != consumer.scope[key] for key in _SCOPE)):
                    raise _refuse("cross_capability_refused")
                self.authorized = True
            self.header, self.pages, self.identity = _inventory_pages(consumer, scoped)
        if consumer.offered_out and consumer.permit_out is None:
            # This session already spent its one inventory for this direction without a permit.
            raise _refuse("cross_stream_owner_invalid")
        if not _number(self.page) or self.page >= len(self.pages) or (self.page and self.scan_id != self.identity):
            raise _refuse("cross_reconcile_evidence_invalid")
        self.outbound, self.selected = outbound, self.pages[self.page]

    def offer(self, deadline):
        self.offered = True
        if self.consumer.permit_out is not None and self.record_id is not None:
            # A later request on a checked stream rides the session's permit: no second inventory.
            self.checking = False
            self._deposit(deadline)
            return
        self.consumer.offered_out = True
        self.consumer.send(dict(self.header, **self.selected, t="reconcile", phase="inventory",
                                scan_id=self.identity), deadline)

    @property
    def question(self):
        """The ask's envelope ID, which an answer names in reply_to; None for a send."""
        envelope = (self.outbound or {}).get("envelope") or {}
        return self.outbound["envelope_id"] if envelope.get("kind") == "ask_question" else None

    def owns(self, frame):
        """Frames in this exchange's outgoing direction answer it (R5.9); the peer's own direction is I's."""
        outgoing, kind = self.consumer.outgoing, frame.get("t")
        if kind == "reconcile":
            return frame.get("phase") in ("continue", "checked") and frame.get("direction") == outgoing
        if kind == "receipt":
            return isinstance(frame.get("body"), dict) and frame["body"].get("direction") == outgoing
        return kind == "refusal" and frame.get("direction") == outgoing

    def handle(self, frame, deadline):
        if self.checking:
            self._checked(frame, deadline)
        else:
            self._answered(frame, deadline)

    def fail(self, failure):
        """One settled answer after a failure: durable evidence first, else UNKNOWN with the cause."""
        if self.status is None:
            status = receipt_status(self.consumer.journal, self.record_id) if self.authorized else None
            self.status = (status if status is not None and status.outcome != "UNKNOWN" else ReceiptStatus(
                "UNKNOWN", self.record_id, code=getattr(failure, "code", "cross_stream_interrupted"),
                detail=getattr(failure, "detail", None)))
        return self.status

    def _checked(self, checked, deadline):
        consumer, journal, session = self.consumer, self.consumer.journal, self.consumer.session
        caller, record_id, sender = self.caller, self.record_id, self.sender
        header, pages, identity, page = self.header, self.pages, self.identity, self.page
        consumer.coordinate(checked, consumer.outgoing)
        if checked.get("scan_id") != identity or checked.get("t") != "reconcile":
            raise _refuse()
        common = {"t", "phase", "pair_id", "direction", "scan_id"}
        if not self.selected["last"]:
            _exact(checked, common | {"next_page"})
            if checked["phase"] != "continue" or not _number(checked["next_page"]) or checked["next_page"] != page + 1:
                raise _refuse()
            self.status = ReceiptStatus("UNKNOWN", record_id, code="cross_reconcile_incomplete",
                                        scan_id=identity, next_page=page + 1)
            return
        _exact(checked, common | {"state", "frontier", "checkpoint_digest"})
        frontier, checkpoint = checked["frontier"], checked["checkpoint_digest"]
        _frontier(frontier, checkpoint)
        if checked["phase"] != "checked" or checked["state"] != ("pruned" if frontier else "current"):
            raise _refuse()
        with journal.ingress_frame(session.opened, "reconcile") as (journal_id, records, _, publish):
            current = _scoped(records, consumer.scope, consumer.outgoing)
            _blocked(current)
            _, _, refreshed = _inventory_pages(consumer, current)
            if refreshed != identity:
                raise _refuse("cross_reconcile_evidence_invalid")
            if (frontier < header["frontier"] or (frontier == header["frontier"]
                and checkpoint != header["checkpoint_digest"])):
                consumer._history_lost(publish, consumer.outgoing, _pick(checked, _HEADER))
            high = max((row.get("delivery_seq", row.get("frontier", 0)) for row in current), default=0)
            if frontier > high:
                raise _refuse("cross_reconcile_evidence_invalid")
            if frontier > header["frontier"]:
                row = dict(consumer.scope, direction=consumer.outgoing, kind="remote_reconcile_frontier",
                           schema_version=1, frontier=frontier, checkpoint_digest=checkpoint)
                _publish(publish, dict(row, id=_id("cross-reconcile-frontier", row)))

        sequences = [entry[0] for entry in self.selected["receipted"] + self.selected["outstanding"]]
        # The checked permit for this side's direction, kept for the session (R6.7: one page per direction).
        consumer.permit_out = (journal_id, records[-1]["seq"], digest(encode_frame(records[-1])),
                               dict(header, frontier=frontier, checkpoint_digest=checkpoint), pages,
                               max(sequences, default=0))
        if record_id is None:
            self.status = ReceiptStatus("reconciled")
            return
        self._deposit(deadline)

    def _deposit(self, deadline):
        """Deposit this exchange's envelope under the session's checked permit (R8.4), then flush it whole."""
        consumer, journal, session = self.consumer, self.consumer.journal, self.consumer.session
        journal_id, position, prefix, expected_header, pages, high = consumer.permit_out

        def check_output_inventory(current_id, current_records):
            if (current_id != journal_id or len(current_records) < position
                or digest(encode_frame(current_records[position - 1])) != prefix):
                return False
            scoped = _scoped(current_records, consumer.scope, consumer.outgoing)
            _blocked(scoped)
            # Concurrent appends may extend a verified prefix (R6.7): an intent allocated after the
            # check, above every checked sequence, is fresh. Anything else must match the checked pages.
            kept = [row for row in scoped if not (row["kind"] == "remote_outbound" and row["delivery_seq"] > high)]
            return _inventory_pages(consumer, kept)[:2] == (expected_header, pages)

        session._output_inventory = check_output_inventory
        session._output_direction = consumer.outgoing
        dispatch = journal.prepare_local_output(self.caller, session.opened, self.record_id, self.sender)
        if not journal.deposit_local_output(dispatch):
            raise _refuse("cross_local_output_pending")
        session._flush_local_output(deadline)
        self.checking = False

    def _answered(self, result, deadline):
        consumer, outbound = self.consumer, self.outbound
        if result.get("t") == "receipt":
            consumer.send(consumer.receipt(result, outbound), deadline)
            self.status = receipt_status(consumer.journal, self.record_id)
            return
        _exact(result, {"t", "pair_id", "direction", "seq", "code"})
        consumer.coordinate(result, consumer.outgoing)
        if (not _number(result["seq"], 1) or result["seq"] != outbound["delivery_seq"]
            or not isinstance(result["code"], str) or result["code"] not in _TRANSIENT):
            raise _refuse()
        self.status = ReceiptStatus("transient_refused", self.record_id, code=result["code"])


def send_outbound(session, caller, record_id, sender, *, deadline, page=0, scan_id=None, hold_for_answer=None):
    """A local request drives one reconciliation page and, when checked, one ask/send.

    The dialler's session is its stream's one reader. Frames answering this exchange go to it,
    and every other frame goes to its I row, so the peer's reverse exchange may interleave
    anywhere, ahead of this exchange's own checked reply included (section 3.6.1, R6.7).

    `hold_for_answer` (a monotonic deadline) is the ask path's: an ask the peer accepted keeps
    the session, and so its bye, until an envelope answering it arrives or that deadline passes
    (section 3.6.1). The 10 s frame gap still bounds a silent wait. A send never holds.
    """
    consumer = _Consumer(session)
    exchange = _Exchange(consumer, caller, record_id, sender, page=page, scan_id=scan_id)
    answered = False
    try:
        exchange.prepare()
        consumer.begin(deadline)
        exchange.offer(deadline)
        last = monotonic()
        while True:
            if exchange.status is not None:
                if exchange.status.outcome == "transient_refused":
                    return exchange.status
                held = (hold_for_answer is not None and exchange.question is not None and not answered
                        and exchange.status.outcome == "delivered_remote")
                # A receipt this side sent waits for its ack (the peer's own exchange), within the frame gap.
                if not held and not consumer.unacked:
                    break
                until = min(deadline, last + _FRAME_GAP, hold_for_answer if held else deadline)
                if session.wait_readable(until) == "timeout":
                    break
            frame = consumer.read(deadline)
            last = monotonic()
            if exchange.status is None and exchange.owns(frame):
                exchange.handle(frame, deadline)
                continue
            consumer.dispatch(frame, deadline)
            if frame.get("t") == "envelope" and frame["envelope"].get("reply_to") == exchange.question:
                answered = True
        consumer.send({"t": "bye"}, deadline)
        if exchange.status.code == "cross_reconcile_incomplete":
            return exchange.status
        # Keep the carrier open until the receiver has consumed the ack and
        # can close in response to bye. Closing here can invalidate its live
        # endpoint proof while the authenticated ack is already buffered.
        try:
            consumer.read(deadline)
        except (EOFError, ssl.SSLEOFError):
            pass
        else:
            raise _refuse()
    except (FloatiError, EOFError, OSError) as failure:
        return exchange.fail(failure)
    finally:
        session.close()
    return receipt_status(consumer.journal, record_id)


def _cause(result):
    """The durable refusal code a peer's receipt names, or None for an accepted one."""
    refused = result.get("refused") if isinstance(result, dict) else None
    return refused.get("code") if isinstance(refused, dict) else None


def receipt_status(journal, record_id):
    """Project durable receipt certainty, independently of connection lifetime."""
    try:
        records = journal.read_committed(require_settled=True).records
    except (FloatiError, OSError):
        return ReceiptStatus("UNKNOWN", record_id, code="cross_receipt_unsettled")
    source = next((row for row in records if row["id"] == record_id), None)
    if source and source["kind"] == "remote_inbound":
        if not isinstance(source.get("receipt_body"), dict) or not isinstance(source.get("receipt_id"), str):
            return ReceiptStatus("UNKNOWN", record_id, code="cross_receipt_unsettled")
        confirmed = any(row["kind"] == "remote_receipt_confirmed" and row.get("inbound_id") == record_id
                        and row["receipt_digest"] == source["receipt_digest"] for row in records)
        outcome = ("received_confirmed" if "accepted" in source["receipt_body"]["result"] else "refused_remote_confirmed")
        return ReceiptStatus(outcome if confirmed else "UNKNOWN", record_id, source["receipt_id"],
                             None if confirmed else "cross_receipt_confirmation_unknown")
    witness = next((row for row in records if row["kind"] == "remote_peer_receipt" and row.get("outbound_id") == record_id), None)
    if witness and source and source["kind"] == "remote_outbound":
        body, witness_digest = sender_receipt(source, witness["receipt_body"]["result"])
        if (body, witness_digest) == (witness["receipt_body"], witness["receipt_digest"]):
            outcome = "delivered_remote" if "accepted" in body["result"] else "refused_remote"
            return ReceiptStatus(outcome, record_id, body["receipt_id"], code=_cause(body["result"]))
    replay = next((row for row in records if row["kind"] == "remote_sender_replay"
                   and record_id == f"remote-outbound-{row['enable_id']}-{row['envelope_id']}"), None)
    if replay is not None:
        try:
            validate_sender_replay(semantic(replay))
            if replay["result"] is not None:
                body, _ = sender_receipt(replay, replay["result"])
                outcome = "delivered_remote" if "accepted" in body["result"] else "refused_remote"
                return ReceiptStatus(outcome, record_id, body["receipt_id"], code=_cause(body["result"]))
        except ProtocolRefusal:
            return ReceiptStatus("UNKNOWN", record_id, code="cross_receipt_unsettled")
    return ReceiptStatus("UNKNOWN", record_id, code="cross_peer_receipt_unknown")
