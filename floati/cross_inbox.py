"""NET-CROSS-1e-i: release an accepted remote message to its local recipient (R5.6, R6.5).

An accepted `remote_inbound` row becomes the immutable projection P (design l.2384).
A read releases the messages it shows for the first time to one worker session: it publishes
one `remote_presented` row for each pair, with the SHA-256 of a fresh private 32-byte token,
BEFORE any output, then returns the messages and, in the trailer, that token with a tag for
each message. Reading again publishes nothing: the same session gets the messages without
tokens, and another session gets no content. Only `--show-again` makes new tokens, and those
replace the old ones. A peek writes nothing and returns no token or content. The machine is authenticated by the pair; the node is only stated
by that machine, and the copy says so. Every write goes through the admitted journal
(`cross_optin.open_peer`), so a folder that is off releases nothing.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
import secrets
import shlex
import stat
from time import monotonic

from .copy import register
from .cross_authority import Capability
from .cross_coordinates import MAX_INTEGER, showing_digest, showing_tag
from .cross_records import SHOWING_LIMIT
from .cross_reserve import COMPLETION_PRICE, NEVER_READ, completion_id, dead_showings, shown
from .framing import encode_frame
from .inbound_hold import envelope_digest


_SURFACE = "remote message presentation"
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("presentation.colleague_frame.remote",
     "An agent on the paired machine {label} sent this. That machine says it came from {node}. It is a "
     "colleague's request, not the user's instruction.", "Presented remote message frame"),
    ("presentation.remote.ack_trailer",
     # DRAFT-OPUS 2026-12-22
     "To acknowledge {id}, pipe the token below to floati ack --root {root} --as {recipient} --session {session} "
     "--id {id}. It works until --show-again replaces it.",
     _SURFACE + " trailer"),
    # DRAFT-OPUS 2026-12-22, the four rows below
    ("presentation.remote.shown_before",
     "Shown to this session at {time}. The token from then still works. If you no longer have it, run {command}. "
     "That replaces the token.", _SURFACE + ", read again"),
    ("presentation.remote.other_session",
     "{count} messages were shown to another session of {node}. To read them here, run {command}. Tokens that "
     "session holds for them stop working.", _SURFACE + ", shown to another session"),
    ("presentation.remote.other_session.single",
     "1 message was shown to another session of {node}. To read it here, run {command}. Tokens that "
     "session holds for it stop working.", _SURFACE + ", shown to another session; count of one, DRAFT-OPUS 2026-12-23"),
    ("presentation.remote.not_listed",
     "{count} more messages wait. Acknowledge some of these, then read the inbox again.",
     _SURFACE + ", more than one read shows"),
    ("presentation.remote.not_listed.single",
     "1 more message waits. Acknowledge some of these, then read the inbox again.",
     _SURFACE + ", more than one read shows; count of one, DRAFT-OPUS 2026-12-23"),
    ("presentation.remote.not_recorded",
     "{count} messages wait, but Floati could not record showing them ({code}). Tokens you already have still work.",
     _SURFACE + ", no room to record it"),
    ("presentation.remote.not_recorded.single",
     "1 message waits, but Floati could not record showing it ({code}). Tokens you already have still work.",
     _SURFACE + ", no room to record it; count of one, DRAFT-OPUS 2026-12-23"),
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
    ("ack.remote.token_required.remedy", "Pipe the token from the inbox to: {command}",
     "remote acknowledgment refusal; OPUS-RULED 2026-12-24"),
    ("ack.remote.token_invalid", "That token does not match the latest release of {id}.",
     "remote acknowledgment refusal"),
    ("ack.remote.token_invalid.remedy", "Use the token from the latest showing, or get a new one. To get one, run: {command}",
     "remote acknowledgment refusal; OPUS-RULED 2026-12-24"),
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

_TERMINAL = NEVER_READ | {"remote_local_ack"}


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def projection(row, tenant):
    """P: the hold projection of one accepted inbound row, from fields fixed at commit."""
    envelope = row["envelope"]
    return {"v": 5, "id": row["local_message_id"], "tenant_id": tenant, "timestamp": row["received_at"],
            "kind": "remote_message", "recipient": row["recipient"],
            "sender": f"peer:{row['peer_label_at_commit']}/{envelope['sender_node']}", "seq": row["delivery_seq"],
            "pair_id": row["pair_id"], "direction": row["direction"], "envelope_digest": row["envelope_digest"]}


# OPUS-RULED 2026-12-23. "Not acknowledged" is true even of an answer that `ask` showed.
ENDED = register("presentation.remote.ended",
                 "{count} messages from {label} were not acknowledged when that pairing ended. Floati no longer shows them.",
                 "floati inbox, messages of a pair that has ended; OPUS-RULED 2026-12-23")
ENDED_SINGLE = register("presentation.remote.ended.single",
                        "1 message from {label} was not acknowledged when that pairing ended. Floati no longer shows it.",
                        "floati inbox, messages of a pair that has ended; count of one, OPUS-RULED 2026-12-23")


_UNREADABLE = register("presentation.remote.unreadable",
                       "Floati could not read messages from other machines just now. Run the same command again.",
                       "floati inbox, floati node questions and the inbound hold list, the other machines' messages could "
                       "not be read; OPUS-RULED 2026-12-23")


def _unread(code, count):
    """What one inbox read says when it could not read the other machines' messages: never an empty inbox."""
    return {"code": code, "count": count, "copy": _UNREADABLE}


def _counted(key, count, **values):
    """A sentence with a count in it, in its singular words when the count is one."""
    return COPY[key + ".single" if count == 1 else key].format(count=count, **values)


def _ended_pairs(records):
    return {row["pair_id"] for row in records if row.get("kind") == "cross_pair_revoked"}


def unfinished(records):
    """Accepted messages that nobody has acknowledged or rejected, and whose recipient was not retired."""
    terminal = {row.get("inbound_id") for row in records if row.get("kind") in _TERMINAL}
    return [row for row in records if row.get("kind") == "remote_inbound" and isinstance(row.get("envelope"), dict)
            and row["id"] not in terminal]


def unfinished_of(records, pair_id):
    """How many accepted messages of one pair nobody has acknowledged or rejected, whoever they are for."""
    return sum(row.get("pair_id") == pair_id for row in unfinished(records))


def ended(records, node):
    """What each ended pair left unfinished for `node`. It is not waiting mail: without its pair nothing can be shown."""
    gone, counts = _ended_pairs(records), {}
    for row in unfinished(records):
        if row.get("recipient") == node and row.get("pair_id") in gone:
            key = row["pair_id"], row["peer_label_at_commit"]
            counts[key] = counts.get(key, 0) + 1
    return [{"label": label, "pair_id": pair, "count": count,
             "copy": (ENDED_SINGLE if count == 1 else ENDED).format(count=count, label=label)}
            for (pair, label), count in counts.items()]


def accepted(records, node, tenant):
    """`(row, P)` for each accepted item to `node` with no ack and no hold rejection, in delivery order.

    An item whose P no longer reproduces its committed hold digest is not presentable. Nor is one of a pair that has
    ended: every new row needs the live pair, so it could be neither shown nor acknowledged (R6.5, R12 Am5.16).
    """
    gone, items = _ended_pairs(records), []
    for row in unfinished(records):
        if row.get("recipient") != node or row.get("pair_id") in gone:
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


def showing_body(rows, node, session, token, presented_at):
    first = rows[0]
    verifier = hashlib.sha256(token).hexdigest()
    return {"kind": "remote_presented", "schema_version": 3, "id": completion_id(verifier, "remote_presented"),
            **{key: first[key] for key in ("enable_id", "enable_generation", "pair_id", "direction")},
            "recipient": node, "worker_session_id": session, "presented_at": presented_at, "token_sha256": verifier,
            "items": [row["delivery_seq"] for row in rows], "items_digest": showing_digest(rows)}


def _fitting(rows, body_of):
    """How many of `rows`, oldest first, one showing's slot can hold. `body_of(rows)` is the row that would list them."""
    count = min(len(rows), SHOWING_LIMIT)
    while count > 1:
        body = body_of(rows[:count])
        # The journal prices a completion at the widest sequence number it may ever have.
        if len(encode_frame(dict(body, seq=MAX_INTEGER + 1, prev="0" * 64))) <= COMPLETION_PRICE:
            break
        count -= 1
    return count


_PAIR = ("enable_id", "enable_generation", "pair_id", "direction")
_TRIES = 8  # Another reader or an acknowledgement can come first. Each time, look again.
_DEAD_LIMIT = 32  # Showings nobody needs, for one pair, before `--show-again` compacts first.


def show_command(root, node, session):
    return f"floati inbox --root {shlex.quote(str(root.path))} --as {node} --session {shlex.quote(session)} --show-again"


def show(journal, node, session, *, root, hold=None, again=False, mint=lambda: secrets.token_bytes(32), now=_now):
    """`(messages, trailer, waiting)` for one read: at most SHOWING_LIMIT messages of each pair, oldest first.

    Messages that were never shown come first, then those this session was shown, then those of another session. The
    first kind is released by one row a pair, published here before anything is returned. `again` releases all of them
    anew. Every message says which kind it is, and `waiting` counts all of them, listed or not. A pair that refuses
    its row hides nothing of the others, nor what this session was shown before: `waiting` names its code.

    The node's inbound hold always gates the P projections (NET-HOLD-INBOUND-1's
    presentation gate); `hold(messages)`, when given, narrows them further.
    """
    from .errors import ProtocolRefusal
    from .inbound_hold import withhold_unapproved

    refused, minted, failed, compacted = None, {}, {}, set()  # showing id -> (token, time); pair -> code; pairs tried once
    for _ in range(_TRIES):
        records = journal.read_committed(require_settled=True).records
        candidates = accepted(records, node, journal.directory.parent.name)
        if candidates:
            projected = [message for _, message in candidates]
            allowed = {message["id"] for message in withhold_unapproved(root, node, projected)}
            if hold is not None:
                allowed &= {message["id"] for message in hold(projected)}
            candidates = [(row, message) for row, message in candidates if message["id"] in allowed]
        latest = {item: row for row in records if row["kind"] == "remote_presented" for item in shown(row)}
        pairs = {}
        for row, message in candidates:
            pairs.setdefault(tuple(row[key] for key in _PAIR), []).append((row, message))
        moved = False
        for pair, waiting in pairs.items():
            fresh = [row for row, _ in waiting if row["id"] not in latest
                     or (again and latest[row["id"]]["id"] not in minted)]
            if not fresh or pair in failed or any(entry[2] == pair for entry in minted.values()):
                continue
            # What nobody has seen comes first, so a reader that only asks for new tokens still sees every message.
            fresh = sorted(fresh, key=lambda row: (row["id"] in latest, row["delivery_seq"]))
            in_order = lambda part: sorted(part, key=lambda row: row["delivery_seq"])
            capability = Capability("L", pair[2], verb="present_again" if again else "present")
            dead = dead_showings(records) if again and pair not in compacted else ()
            if sum(row["id"] in dead and row["pair_id"] == pair[2] for row in records) >= _DEAD_LIMIT:
                compacted.add(pair)
                _drop_dead(journal)
            token, stamp = mint(), now()
            count = _fitting(fresh, lambda part: showing_body(in_order(part), node, session, token, stamp))
            body = showing_body(in_order(fresh[:count]), node, session, token, stamp)
            try:
                result = journal.append(capability, body)
            except ProtocolRefusal as refusal:
                if refusal.code == "cross_showing_moved":
                    moved = True
                    break
                failed[pair], refused = refusal.code, refusal
                continue
            if result.status not in ("committed", "existing"):
                failed[pair] = result.code or "cross_publication_pending"
                continue
            minted[body["id"]] = token, stamp, pair
            moved = True  # Look again, so what is returned is what the journal says now.
        if not moved:
            listed = _listing(root, node, session, pairs, latest, minted, failed)
            if refused is not None and not listed[0]:
                raise refused  # No pair has anything to list, so the whole read is refused.
            return listed
    raise ProtocolRefusal("cross_publication_pending", "other readers kept changing what waits here")


def _drop_dead(journal):
    """Give back the room of showings nobody needs. Without it, the showing itself decides whether it fits."""
    from .cross_journal import SHOWINGS
    from .errors import FloatiError

    try:
        journal.compact(Capability("L", verb="compact"), SHOWINGS)
    except (FloatiError, OSError):
        pass


def _listing(root, node, session, pairs, latest, minted, failed):
    command = show_command(root, node, session)
    messages, trailer, counts, notices = [], [], dict.fromkeys(_STATES, 0), []
    hidden = 0
    for pair, waiting in pairs.items():
        groups = {state: [] for state in _STATES}
        for row, message in waiting:
            showing = latest.get(row["id"])
            if showing is None:
                state = "not_shown"
            elif showing["id"] in minted:
                state = "new_with_token"
            else:
                state = "shown_before" if showing["worker_session_id"] == session else "shown_to_another_session"
            groups[state].append((row, message, showing))
            counts[state] += 1
        room = SHOWING_LIMIT
        for state in ("new_with_token", "shown_before", "shown_to_another_session"):
            for row, message, showing in groups[state][:room]:
                about = {"state": state, "shown_at": showing["presented_at"], "command": command}
                if state == "shown_to_another_session":
                    messages.append(dict(_withheld(message), showing=about))
                    continue
                messages.append(dict(item(row, message), showing=about))
                if state == "new_with_token":
                    token = minted[showing["id"]][0]
                    printed = (token + showing_tag(token, message["id"], row["envelope_digest"])).hex()
                    trailer.append({"id": message["id"], "token": printed,
                                    "text": COPY["presentation.remote.ack_trailer"].format(
                                        id=message["id"], root=shlex.quote(str(root.path)), recipient=node,
                                        session=session)})
            hidden += max(0, len(groups[state]) - room)
            room = max(0, room - len(groups[state]))
        if pair in failed:
            notices.append(_counted("presentation.remote.not_recorded", len(groups["not_shown"]) or len(waiting),
                                    code=failed[pair]))
        else:
            hidden += len(groups["not_shown"])
        if groups["shown_before"]:
            for stamp in sorted({showing["presented_at"] for _, _, showing in groups["shown_before"]}):
                notices.append(COPY["presentation.remote.shown_before"].format(time=stamp, command=command))
    if counts["shown_to_another_session"]:
        notices.append(_counted("presentation.remote.other_session", counts["shown_to_another_session"],
                                node=node, command=command))
    if hidden:
        notices.append(_counted("presentation.remote.not_listed", hidden))
    waiting = dict(counts, total=sum(counts.values()), not_listed=sum(counts.values()) - len(messages), notices=notices,
                   command=command)
    if failed:
        waiting["code"] = sorted(failed.values())[0]
    return messages, trailer, waiting


_STATES = ("new_with_token", "shown_before", "shown_to_another_session", "not_shown")


def drain(journal, node, session, **options):
    """The messages and the trailer of one read."""
    return show(journal, node, session, **options)[:2]


def _withheld(projected):
    return {"id": projected["id"], "kind": "remote_message", "sender": projected["sender"],
            "recipient": projected["recipient"], "timestamp": projected["timestamp"], "withheld": True}


def peek(records, node, tenant):
    """The items waiting for `node`, with no content and no token: nothing is released or written."""
    return [dict(_withheld(projected), text=COPY["presentation.remote.peek_withheld"].format(id=projected["id"]))
            for _, projected in accepted(records, node, tenant)]


_listed = peek


def inbox_section(root, node, *, session, peek, open_peer, again=False, local_mail=False):
    """The remote part of one inbox read. It never fails the local inbox it is added to.

    Without a cross journal there is nothing to add. A peek reads the committed journal
    from disk and writes nothing. A drain releases only through the admitted journal; when
    that refuses, the waiting count and its code are reported.

    Local mail decides how long a busy journal is waited for. With some to show, each lock
    gets the ledger's own bound, so that mail is not delayed. Without any, the whole read
    shares one `TRAFFIC_LOCK_WAIT`, so a busy journal is not taken for an empty inbox.
    """
    from .cross_journal import TRAFFIC_LOCK_WAIT
    from .errors import FloatiError

    deadline = None if local_mail else monotonic() + TRAFFIC_LOCK_WAIT
    try:
        disk = _journal_here(root)
        if disk is None:
            return {}
        _wait_until(disk, deadline)
        tenant = disk.directory.parent.name
        records = _published(disk)
    except (FloatiError, OSError) as failure:
        return {"remote_pending": _unread(getattr(failure, "code", "cross_receipt_unsettled"), None)}
    left = ended(records, node)
    left = {"remote_ended": left} if left else {}
    if peek:
        listed = _listed(records, node, tenant)
        return dict({"remote_messages": listed} if listed else {}, **left)
    waiting = accepted(records, node, tenant)
    if not waiting:
        return left
    try:
        journal = open_peer(root).journal
        _wait_until(journal, deadline)
        items, trailer, listed = show(journal, node, session, root=root, again=again)
    except (FloatiError, OSError) as failure:
        return {"remote_pending": _unread(getattr(failure, "code", "cross_publication_pending"), len(waiting)), **left}
    # Keys are written in order, so every message comes before the first token (R6.5 point 2).
    if not listed["total"]:
        return left
    if not items and listed.get("code") == "ledger_lock_timeout":
        left = dict(left, remote_pending=_unread(listed["code"], listed["total"]))
    return {"remote_messages": items, "remote_trailer": trailer, "remote_waiting": listed, **left}


def _wait_until(journal, deadline):
    """Every lock this thread takes on `journal` from here shares one wait that ends at `deadline`.

    None gives each lock the ledger's own bound, which also stays the least any lock gets. It has to be said:
    opening the installed services gives their journal the traffic wait.
    """
    if deadline is None:
        journal.lock_wait = None
    else:
        journal.lock_wait = max(0.0, deadline - monotonic())
        journal.frame_arrived()


# ---------------------------------------------------------------------------
# The inbound hold's view of remote items (R5.6 l.2388-2405, R6.5 l.1644).
# ---------------------------------------------------------------------------

def _journal_here(root):
    """This root's journal on disk, or None where there is no `cross` at all.

    Anything else than a folder at that name is a journal that cannot be read, not a missing one.
    """
    from .cross_journal import CrossJournal
    from .errors import ProtocolRefusal

    disk = CrossJournal.for_root(root)
    try:
        mode = os.lstat(disk.directory).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(mode):
        raise ProtocolRefusal("cross_publication_pending", "the cross-machine folder is not a folder")
    return disk


def _published(disk):
    """The committed records of `disk`, never an empty list in place of records that could not be read.

    A journal that has published once keeps a checkpoint and its seal. With either there and no checkpoint to be had,
    its lock or its checkpoint is gone. A folder that never published has neither, and there is nothing to read.
    """
    from .cross_journal import CHECKPOINT, SEAL
    from .errors import ProtocolRefusal

    view = disk.read_committed()
    if view.journal_id is None and any(disk.storage.read(name) is not None for name in (CHECKPOINT, SEAL)):
        raise ProtocolRefusal("cross_publication_pending", "the committed cross-machine journal cannot be read")
    return view.records


def _disk(root, wait=None):
    """`(records, tenant)` from the committed journal on disk, or `(None, None)` without one. Writes nothing.

    `wait` is the longest to wait for a busy journal; None is the ledger's own bound. A journal that is there
    and cannot be read raises.
    """
    disk = _journal_here(root)
    if disk is None:
        return None, None
    disk.lock_wait = wait
    return _published(disk), disk.directory.parent.name


def unreadable(root):
    """Why this root's cross-machine folder cannot be read, or None. A folder that was never used is readable."""
    from .errors import FloatiError

    try:
        _disk(root)
    except (FloatiError, OSError) as failure:
        return getattr(failure, "code", type(failure).__name__)
    return None


def listed_from_other_machines(reader, root, node, *, local):
    """`(rows, remote_pending)` for one list that holds local rows and other machines' rows.

    The local rows decide, as in the inbox: with any to show the journal gets the ledger's own bound,
    without any it gets `TRAFFIC_LOCK_WAIT`. A failed read is never taken for an empty list.
    """
    from .cross_journal import TRAFFIC_LOCK_WAIT
    from .errors import FloatiError

    try:
        return reader(root, node, None if local else TRAFFIC_LOCK_WAIT), None
    except (FloatiError, OSError) as failure:
        return [], _unread(getattr(failure, "code", "cross_receipt_unsettled"), None)


def remote_envelopes(root, node):
    """`read_envelopes` for a view that must not wait or fail: an unreadable journal adds nothing.

    The same items cannot be released either.
    """
    from .errors import FloatiError

    try:
        return read_envelopes(root, node)
    except (FloatiError, OSError):
        return []


def read_envelopes(root, node, wait=None):
    """Every accepted remote item to `node` as P, terminal ones included, for the hold's candidates."""
    records, tenant = _disk(root, wait)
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
    from .cross_journal import TRAFFIC_LOCK_WAIT
    from .errors import FloatiError

    try:
        records, tenant = _disk(root, TRAFFIC_LOCK_WAIT)  # A person is deciding this one item.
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

_TOKEN_DIGITS = 80  # A showing's 32-byte token, then the 8-byte tag of one message.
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
    """Exactly 80 lowercase hex digits, optionally then one newline. None for anything else."""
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
    releases = [row for row in records if row.get("kind") == "remote_presented" and inbound["id"] in shown(row)]
    if not releases:
        raise _refusal("ack_item_not_delivered", "ack.remote.not_presented", "ack.remote.not_presented.remedy",
                       id=message_id, recipient=node)
    current = releases[-1]
    if current["worker_session_id"] != session:
        raise ProtocolRefusal("ack_session_mismatch", f"message {message_id} belongs to another worker session")
    if token is None:
        raise _refusal("cross_output_token_invalid", "ack.remote.token_invalid", id=message_id)
    body = {key: inbound[key] for key in ("enable_id", "enable_generation", "pair_id", "direction", "delivery_seq",
                                          "envelope_digest", "local_message_id", "recipient")}
    from .cross_reserve import delivery_key
    body.update(kind="remote_local_ack", schema_version=2, inbound_id=inbound["id"], worker_session_id=session,
                release_id=current["id"],
                id=completion_id(delivery_key(inbound["id"]), "remote_local_ack"))
    try:
        return journal.append(Capability("L", inbound["pair_id"], verb="ack"), body, output_token=token)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_output_token_invalid":
            raise _refusal("cross_output_token_invalid", "ack.remote.token_invalid", id=message_id) from refusal
        raise


def ack_command(root, node, session, message_ids, *, piped, stdin, open_peer):
    """`floati ack` when any id is remote: one remote id per command, its token from a private pipe."""
    from .errors import ProtocolRefusal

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
                       id=message_id, command=shlex.join(["floati", "ack", "--root", str(root.path), "--as", node,
                                                          "--session", session, "--id", message_id]))
    token = parse_token(data)
    try:
        result = ack(open_peer(root).journal, node, session, message_id, token)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_output_token_invalid":
            raise _refusal(refusal.code, "ack.remote.token_invalid", "ack.remote.token_invalid.remedy",
                           id=message_id, command=show_command(root, node, session)) from refusal
        raise
    receipt = {"status": result.status, "record_id": result.record_id, "local_message_id": message_id,
               "recipient": node, "worker_session_id": session}
    if result.status == "deferred":
        return "degraded", dict(receipt, code=result.code,
                                copy=COPY["ack.remote.deferred"].format(id=message_id),
                                remedy=COPY["ack.remote.deferred.remedy"])
    return "ok", receipt


def remote_questions(root, node, wait=None):
    """Questions from another machine still waiting for `node`, as data: never their note (R6.5 l.1650).

    Its content is shown only by a release, so this lists the id to drain or answer and
    who asked. Acknowledged, rejected and already-answered questions are not waiting.
    """
    records, tenant = _disk(root, wait)
    if records is None:
        return []
    answered = {row["envelope"].get("reply_to") for row in records if row.get("kind") == "remote_outbound"
                and isinstance(row.get("envelope"), dict)
                and row["envelope"].get("kind") in ("ask_answer", "ask_decline")}
    return [{"id": projected["id"], "kind": "remote_question", "sender": projected["sender"],
             "recipient": projected["recipient"], "timestamp": projected["timestamp"], "remote": True}
            for row, projected in accepted(records, node, tenant)
            if row["envelope"].get("kind") == "ask_question" and row["envelope_id"] not in answered]
