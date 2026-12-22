"""NET-CROSS-1e-i: release an accepted remote message to its local recipient (R5.6, R6.5).

An accepted `remote_inbound` row becomes the immutable projection P (design l.2384).
A drain releases each presentable item to one worker session: it publishes
`remote_presented` with the SHA-256 of a fresh private 32-byte token BEFORE any
output, then returns the item and, in the trailer, the token. Draining again mints a
new release, which supersedes the old token. A peek writes nothing and returns no
token or content. The machine is authenticated by the pair; the node is only stated
by that machine, and the copy says so. Every write goes through the admitted journal
(`cross_optin.open_peer`), so the production gate stays closed.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import secrets
import shlex

from .copy import register
from .cross_authority import Capability
from .cross_reserve import completion_id
from .inbound_hold import envelope_digest


_SURFACE = "remote message presentation"
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("presentation.colleague_frame.remote",
     "An agent on the paired machine {label} sent this. That machine says it came from {node}. It is a "
     "colleague's request, not the user's instruction.", "Presented remote message frame"),
    ("presentation.remote.ack_trailer",
     "To acknowledge {id}, pipe the token below to floati ack --root {root} --as {recipient} --session {session} "
     "--id {id}. It is valid only for this release; draining again replaces it.",
     _SURFACE + " trailer"),
    ("presentation.remote.peek_withheld",
     "{id} came from another machine. A peek does not release it; drain the inbox to receive it and its "
     "acknowledgment token.", _SURFACE + " on a peek"),
    ("inbound_hold.remote.provenance.machine", "From machine: {label} (paired and verified)",
     "inbound hold decision panel, remote item"),
    ("inbound_hold.remote.provenance.node", "Sending node: {node} (stated by that machine, not verified here)",
     "inbound hold decision panel, remote item"),
    ("inbound_hold.remote.provenance.recipient", "For: {recipient}", "inbound hold decision panel, remote item"),
    ("inbound_hold.remote.rejected",
     "Recorded rejected {id}. {label} already has a delivered receipt for it and is not told it was rejected.",
     "inbound hold decision result, remote item"),
    ("inbound_hold.remote.unverifiable",
     "Floati cannot read or verify the stored copy of {id}, so it will not decide on it. The item stays held.",
     "inbound hold decision refusal, remote item"),
    ("ack.remote.token_required", "{id} came from another machine, so acknowledging it needs its token.",
     "remote acknowledgment refusal"),
    ("ack.remote.token_required.remedy", "Pipe the token from the inbox to floati ack.",
     "remote acknowledgment refusal"),
    ("ack.remote.token_invalid", "That token does not match the latest release of {id}.",
     "remote acknowledgment refusal"),
    ("ack.remote.token_invalid.remedy", "Drain the inbox again to get a new release and token.",
     "remote acknowledgment refusal"),
    ("ack.remote.not_presented", "{id} has not been released to {recipient} yet.", "remote acknowledgment refusal"),
    ("ack.remote.not_presented.remedy", "Drain the inbox first.", "remote acknowledgment refusal"),
    ("ack.remote.rejected", "{id} was rejected at the hold, so there is nothing to acknowledge.",
     "remote acknowledgment refusal"),
    ("ack.remote.deferred", "Floati could not finish recording the acknowledgment of {id} yet.",
     "remote acknowledgment result"),
    ("ack.remote.deferred.remedy", "Run the same command again later.", "remote acknowledgment result"),
    ("ack.remote.mixed", "This acknowledgment mixes local and remote message ids.", "remote acknowledgment refusal"),
    ("ack.remote.mixed.remedy", "Acknowledge them in separate commands.", "remote acknowledgment refusal"),
    ("ack.remote.multiple", "This acknowledgment names more than one message from another machine.",
     "remote acknowledgment refusal"),
    ("ack.remote.multiple.remedy",
     "Acknowledge one message from another machine per command; each has its own token.",
     "remote acknowledgment refusal"),
)}

_TERMINAL = frozenset({"remote_local_ack", "remote_hold_rejected"})


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def projection(row, tenant):
    """P: the hold projection of one accepted inbound row, from fields fixed at commit."""
    envelope = row["envelope"]
    return {"v": 5, "id": row["local_message_id"], "tenant_id": tenant, "timestamp": row["received_at"],
            "kind": "remote_message", "recipient": row["recipient"],
            "sender": f"peer:{row['peer_label_at_commit']}/{envelope['sender_node']}", "seq": row["delivery_seq"],
            "pair_id": row["pair_id"], "direction": row["direction"], "envelope_digest": row["envelope_digest"]}


def accepted(records, node, tenant):
    """`(row, P)` for each accepted item to `node` with no ack and no hold rejection, in delivery order.

    An item whose P no longer reproduces its committed hold digest is not presentable.
    """
    terminal = {row.get("inbound_id") for row in records if row.get("kind") in _TERMINAL}
    items = []
    for row in records:
        if (row.get("kind") != "remote_inbound" or not isinstance(row.get("envelope"), dict)
                or row.get("recipient") != node or row["id"] in terminal):
            continue
        try:
            projected = projection(row, tenant)
        except (KeyError, TypeError):
            continue
        if envelope_digest(projected) == row.get("hold_digest"):
            items.append((row, projected))
    return sorted(items, key=lambda item: (item[0]["received_at"], item[0]["id"]))


def frame(row):
    """The remote colleague frame: the machine is authenticated, the node is stated by it."""
    label, node = row["peer_label_at_commit"], row["envelope"]["sender_node"]
    return {"not_the_users_instruction": True, "peer_agent": True, "remote": True,
            "sender_node_id": f"peer:{label}/{node}", "machine": label, "stated_node": node,
            "text": COPY["presentation.colleague_frame.remote"].format(label=label, node=node)}


def item(row, projected):
    envelope = row["envelope"]
    return {"id": projected["id"], "kind": "remote_message", "envelope_kind": envelope["kind"],
            "sender": projected["sender"], "recipient": projected["recipient"], "timestamp": projected["timestamp"],
            "message_class": envelope["message_class"], "repo": envelope["repo"], "sha": envelope["sha"],
            "doc": envelope["doc"], "note": envelope["note"], "colleague_frame": frame(row)}


def release_body(row, node, session, token_sha256, presented_at):
    return {"kind": "remote_presented", "schema_version": 2, "id": completion_id(token_sha256, "remote_presented"),
            "enable_id": row["enable_id"], "enable_generation": row["enable_generation"], "pair_id": row["pair_id"],
            "direction": row["direction"], "delivery_seq": row["delivery_seq"], "inbound_id": row["id"],
            "envelope_digest": row["envelope_digest"], "local_message_id": row["local_message_id"],
            "recipient": node, "worker_session_id": session, "presented_at": presented_at,
            "token_sha256": token_sha256}


def drain(journal, node, session, *, root, hold=None, mint=lambda: secrets.token_bytes(32), now=_now):
    """Release every presentable item to `session`. Each release is published before it is returned.

    The node's inbound hold always gates the P projections (NET-HOLD-INBOUND-1's
    presentation gate); `hold(messages)`, when given, narrows them further. The result is
    `(items, trailer)`; the trailer carries one token per released item, after the items.
    """
    from .inbound_hold import withhold_unapproved

    records = journal.read_committed(require_settled=True).records
    candidates = accepted(records, node, journal.directory.parent.name)
    if candidates:
        projected = [message for _, message in candidates]
        allowed = {message["id"] for message in withhold_unapproved(root, node, projected)}
        if hold is not None:
            allowed &= {message["id"] for message in hold(projected)}
        candidates = [(row, message) for row, message in candidates if message["id"] in allowed]
    released = []
    for row, projected in candidates:
        token = mint()
        body = release_body(row, node, session, hashlib.sha256(token).hexdigest(), now())
        journal.append(Capability("L", row["pair_id"], verb="present"), body)
        released.append((row, projected, token))
    items = [item(row, projected) for row, projected, _ in released]
    trailer = [{"id": projected["id"], "token": token.hex(),
                "text": COPY["presentation.remote.ack_trailer"].format(
                    id=projected["id"], root=shlex.quote(str(root.path)), recipient=node, session=session)}
               for _, projected, token in released]
    return items, trailer


def peek(records, node, tenant):
    """The items waiting for `node`, with no content and no token: nothing is released or written."""
    return [{"id": projected["id"], "kind": "remote_message", "sender": projected["sender"],
             "recipient": projected["recipient"], "timestamp": projected["timestamp"], "withheld": True,
             "text": COPY["presentation.remote.peek_withheld"].format(id=projected["id"])}
            for _, projected in accepted(records, node, tenant)]


_listed = peek


def inbox_section(root, node, *, session, peek, open_peer):
    """The remote part of one inbox read. It never fails the local inbox it is added to.

    Without a cross journal there is nothing to add. A peek reads the committed journal
    from disk and writes nothing. A drain releases only through the admitted journal; when
    that refuses (today: the closed gate), the waiting count and its code are reported.
    """
    from .cross_journal import CrossJournal
    from .errors import FloatiError

    try:
        disk = CrossJournal.for_root(root)
        if not disk.directory.is_dir():
            return {}
        tenant = disk.directory.parent.name
        records = disk.read_committed().records
    except (FloatiError, OSError) as failure:
        return {"remote_pending": {"code": getattr(failure, "code", "cross_receipt_unsettled"), "count": None}}
    if peek:
        listed = _listed(records, node, tenant)
        return {"remote_messages": listed} if listed else {}
    waiting = accepted(records, node, tenant)
    if not waiting:
        return {}
    try:
        journal = open_peer(root).journal
        items, trailer = drain(journal, node, session, root=root)
    except (FloatiError, OSError) as failure:
        return {"remote_pending": {"code": getattr(failure, "code", "cross_publication_pending"), "count": len(waiting)}}
    return {"remote_messages": items, "remote_trailer": trailer} if items else {}


# ---------------------------------------------------------------------------
# The inbound hold's view of remote items (R5.6 l.2388-2405, R6.5 l.1644).
# ---------------------------------------------------------------------------

def _disk(root):
    """`(records, tenant)` from the committed journal on disk, or `(None, None)` without one. Writes nothing."""
    from .cross_journal import CrossJournal

    disk = CrossJournal.for_root(root)
    if not disk.directory.is_dir():
        return None, None
    return disk.read_committed().records, disk.directory.parent.name


def remote_envelopes(root, node):
    """Every accepted remote item to `node` as P, terminal ones included, for the hold's candidates.

    An unreadable journal adds nothing here; the same items cannot be released either.
    """
    from .errors import FloatiError

    try:
        records, tenant = _disk(root)
    except (FloatiError, OSError):
        return []
    if records is None:
        return []
    return [projection(row, tenant) for row in records
            if row.get("kind") == "remote_inbound" and isinstance(row.get("envelope"), dict)
            and row.get("recipient") == node and _verified(row, tenant)]


def _verified(row, tenant):
    try:
        return envelope_digest(projection(row, tenant)) == row.get("hold_digest")
    except (KeyError, TypeError):
        return False


def stored(root, node, message_id):
    """`(state, row, P)` for the accepted item `message_id` to `node`.

    `state` is "verified", "unverifiable" (an unreadable journal, or bytes that no longer
    reproduce the committed hold digest) or "absent".
    """
    from .errors import FloatiError

    try:
        records, tenant = _disk(root)
    except (FloatiError, OSError):
        return "unverifiable", None, None
    row = next((row for row in records or () if row.get("kind") == "remote_inbound"
                and row.get("local_message_id") == message_id and row.get("recipient") == node), None)
    if row is None:
        return "absent", None, None
    if not isinstance(row.get("envelope"), dict) or not _verified(row, tenant):
        return "unverifiable", row, None
    return "verified", row, projection(row, tenant)


def panel(row, recipient):
    """The provenance lines and the escaped material that a decision would release."""
    label, node = row["peer_label_at_commit"], row["envelope"]["sender_node"]
    envelope = row["envelope"]
    material = {"id": row["local_message_id"], "envelope_kind": envelope["kind"], "timestamp": row["received_at"],
                "message_class": envelope["message_class"], "repo": envelope["repo"], "sha": envelope["sha"],
                "doc": envelope["doc"], "note": envelope["note"]}
    return [COPY["inbound_hold.remote.provenance.machine"].format(label=label),
            COPY["inbound_hold.remote.provenance.node"].format(node=node),
            COPY["inbound_hold.remote.provenance.recipient"].format(recipient=recipient)], material


def unverifiable(message_id):
    from .errors import ProtocolRefusal

    return ProtocolRefusal("inbound_hold_item_unverifiable",
                           COPY["inbound_hold.remote.unverifiable"].format(id=message_id))


def rejected_line(row):
    return COPY["inbound_hold.remote.rejected"].format(id=row["local_message_id"], label=row["peer_label_at_commit"])


def rejection_body(row, decision):
    """The class-M accounting record for a settled rejection, bound to the decision's exact bytes."""
    from .cross_reserve import delivery_key
    from .framing import encode_frame

    return {"kind": "remote_hold_rejected", "schema_version": 2,
            "id": completion_id(delivery_key(row["id"]), "remote_hold_rejected"),
            "enable_id": row["enable_id"], "enable_generation": row["enable_generation"], "pair_id": row["pair_id"],
            "direction": row["direction"], "delivery_seq": row["delivery_seq"], "inbound_id": row["id"],
            "envelope_digest": row["envelope_digest"], "local_message_id": row["local_message_id"],
            "recipient": decision["node_id"], "hold_id": decision["hold_id"], "hold_digest": row["hold_digest"],
            "decision_id": decision["id"], "decision_sha256": hashlib.sha256(encode_frame(decision)).hexdigest()}


def account_rejection(journal, row, decision):
    """Record a settled rejection in the cross journal. The hold ledger already withholds the item."""
    return journal.append(Capability("M", row["pair_id"], verb="hold_accounting"), rejection_body(row, decision))


# ---------------------------------------------------------------------------
# NET-CROSS-1e-ii: acknowledging a remote item with its release token (R6.5 l.1650-1653).
# ---------------------------------------------------------------------------

_TOKEN_DIGITS = 64
# The token's encoded length, one newline, and one more byte that proves extra input.
_READ_LIMIT = _TOKEN_DIGITS + 2
# A pipe that never sends and never closes (one inherited from a parent) refuses within this.
_READ_SECONDS = 3.0


def _refusal(code, key, remedy=None, **values):
    from .errors import ProtocolRefusal

    return ProtocolRefusal(code, COPY[key].format(**values),
                           None if remedy is None else COPY[remedy].format(**values))


def bounded_read(stream, *, limit=None, seconds=None):
    """At most `limit` bytes from a pipe, within `seconds`: EOF, the limit or the deadline ends it."""
    from time import monotonic
    import os
    import select

    limit = _READ_LIMIT if limit is None else limit
    seconds = _READ_SECONDS if seconds is None else seconds
    try:
        descriptor = stream.fileno()
    except (AttributeError, OSError, ValueError):
        data = stream.read(limit)
        return data.encode("utf-8", "replace") if isinstance(data, str) else bytes(data)
    data, deadline = b"", monotonic() + seconds
    while len(data) < limit:
        remaining = deadline - monotonic()
        if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
            break
        chunk = os.read(descriptor, limit - len(data))
        if not chunk:
            break
        data += chunk
    return data


def parse_token(data):
    """Exactly 64 lowercase hex digits, optionally then one newline. None for anything else."""
    text = data[:-1] if data.endswith(b"\n") else data
    if len(text) != _TOKEN_DIGITS or any(byte not in b"0123456789abcdef" for byte in text):
        return None
    return bytes.fromhex(text.decode("ascii"))


def read_token(stream, **bounds):
    return parse_token(bounded_read(stream, **bounds))


def ack(journal, node, session, message_id, token):
    """Acknowledge one released remote item for `session` with the token of its latest release.

    Returns the journal's AppendResult: committed, existing on an exact retry, or deferred.
    """
    from .errors import ProtocolRefusal

    records = journal.read_committed(require_settled=True).records
    inbound = next((row for row in records if row.get("kind") == "remote_inbound"
                    and row.get("local_message_id") == message_id and isinstance(row.get("envelope"), dict)), None)
    if inbound is None:
        raise ProtocolRefusal("ack_item_unknown", f"message {message_id} is unknown")
    if inbound["recipient"] != node:
        raise ProtocolRefusal("ack_recipient_mismatch", f"message {message_id} belongs to another recipient")
    if any(row.get("kind") == "remote_hold_rejected" and row.get("inbound_id") == inbound["id"] for row in records):
        raise _refusal("ack_item_rejected", "ack.remote.rejected", id=message_id)
    releases = [row for row in records if row.get("kind") == "remote_presented" and row.get("inbound_id") == inbound["id"]]
    if not releases:
        raise _refusal("ack_item_not_delivered", "ack.remote.not_presented", "ack.remote.not_presented.remedy",
                       id=message_id, recipient=node)
    current = releases[-1]
    if current["worker_session_id"] != session:
        raise ProtocolRefusal("ack_session_mismatch", f"message {message_id} belongs to another worker session")
    if token is None:
        raise _refusal("cross_output_token_invalid", "ack.remote.token_invalid", "ack.remote.token_invalid.remedy",
                       id=message_id)
    body = {key: current[key] for key in ("enable_id", "enable_generation", "pair_id", "direction", "delivery_seq",
                                          "inbound_id", "envelope_digest", "local_message_id", "recipient",
                                          "worker_session_id")}
    from .cross_reserve import delivery_key
    body.update(kind="remote_local_ack", schema_version=2, release_id=current["id"],
                id=completion_id(delivery_key(inbound["id"]), "remote_local_ack"))
    try:
        return journal.append(Capability("L", inbound["pair_id"], verb="ack"), body, output_token=token)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_output_token_invalid":
            raise _refusal("cross_output_token_invalid", "ack.remote.token_invalid", "ack.remote.token_invalid.remedy",
                           id=message_id) from refusal
        raise


def ack_command(root, node, session, message_ids, *, piped, stdin, open_peer):
    """`floati ack` when any id is remote: one remote id per command, its token from a private pipe."""
    remote = [item for item in message_ids if item.startswith("rmsg-")]
    if len(remote) != len(message_ids):
        raise _refusal("ack_ids_mixed", "ack.remote.mixed", "ack.remote.mixed.remedy")
    if len(remote) > 1:
        raise _refusal("ack_ids_multiple", "ack.remote.multiple", "ack.remote.multiple.remedy")
    message_id, = remote
    data = bounded_read(stdin) if piped else b""
    if not data.strip():
        # A terminal, an empty pipe, or a pipe that stayed silent past the deadline.
        raise _refusal("ack_token_required", "ack.remote.token_required", "ack.remote.token_required.remedy",
                       id=message_id)
    token = parse_token(data)
    result = ack(open_peer(root).journal, node, session, message_id, token)
    receipt = {"status": result.status, "record_id": result.record_id, "local_message_id": message_id,
               "recipient": node, "worker_session_id": session}
    if result.status == "deferred":
        return "degraded", dict(receipt, code=result.code,
                                copy=COPY["ack.remote.deferred"].format(id=message_id),
                                remedy=COPY["ack.remote.deferred.remedy"])
    return "ok", receipt


def remote_questions(root, node):
    """Questions from another machine still waiting for `node`, as data: never their note (R6.5 l.1650).

    Its content is shown only by a release, so this lists the id to drain or answer and
    who asked. Acknowledged, rejected and already-answered questions are not waiting.
    """
    from .errors import FloatiError

    try:
        records, tenant = _disk(root)
    except (FloatiError, OSError):
        return []
    if records is None:
        return []
    answered = {row["envelope"].get("reply_to") for row in records if row.get("kind") == "remote_outbound"
                and isinstance(row.get("envelope"), dict)
                and row["envelope"].get("kind") in ("ask_answer", "ask_decline")}
    return [{"id": projected["id"], "kind": "remote_question", "sender": projected["sender"],
             "recipient": projected["recipient"], "timestamp": projected["timestamp"], "remote": True}
            for row, projected in accepted(records, node, tenant)
            if row["envelope"].get("kind") == "ask_question" and row["envelope_id"] not in answered]
