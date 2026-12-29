"""One disposable event index with authenticated per-recipient membership.

Every source byte participates in the checkpoint chain. A complete native
event replay certifies a rebuild; selected reads never turn missing cache
evidence into message absence. Native send/retract writers advance the same
artifact while they retain the event-ledger lock.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import stat

from . import jsonl, records, send_prefix
from .bus_epoch import epoch_guard
from .errors import IntegrityFailure, ProtocolRefusal
from .key_prefix import KeyPrefix
from .sha256_midstate import SHA256


CACHE_NAME = ".inbox-prefix"
RELATIVE = Path("events.jsonl")
FORMAT = "inbox-prefix-v2"
FIRST = "physical"
ARCHIVES = "lineage"


def storage_declaration():
    """Expose the native index writer's roles without opening its bank."""
    return KeyPrefix.storage_declaration(relative=RELATIVE, cache_name=CACHE_NAME)


def recipient_key(recipient, ordinal):
    return json.dumps([recipient, ordinal], ensure_ascii=True, separators=(",", ":"))


def _ask_thread(row):
    return row["id"] if row["kind"] == "ask_question" else row["reply_to"]


def _ask_key(kind, key, sender=None):
    if kind in {"ask_answer", "ask_decline"}:
        kind = "terminal"
    if kind == "ask_timeout":
        return None
    return recipient_key(kind, key) if sender is None else json.dumps(
        [kind, key, sender], ensure_ascii=True, separators=(",", ":"))


def _ask_row_key(row):
    kind = row["kind"]
    return _ask_key(kind, row["idempotency_key"], row.get("sender") if kind == "ask_presentation" else None)


def _ask_digest(state):
    if (type(state) is not dict or set(state) != {"state", "length", "tail"}
            or type(state["tail"]) is not str or len(state["tail"]) > 126):
        raise send_prefix.CacheMiss()
    return SHA256(state=state["state"], length=state["length"], tail=bytes.fromhex(state["tail"]))


def _digest_state(digest):
    return {"state": list(digest.state), "length": digest.length, "tail": digest.tail.hex()}


def _archive_identity(path, snapshot=None):
    from .bus_epoch import _epoch_archive_snapshot, _selected_member_identity

    status = path.lstat() if snapshot is None else snapshot[0][2]
    if stat.S_ISREG(status.st_mode):
        # The admitted ZIP is one physical file. Checking its complete
        # identity must not inflate any members on the warm path.
        return list(_selected_member_identity(status))
    members = _epoch_archive_snapshot(path) if snapshot is None else snapshot
    return hashlib.sha256(send_prefix._bytes([
        (name, plane, _selected_member_identity(member)) for name, plane, member in members
    ])).hexdigest()


def _archive_lineage(root):
    from .archive_retention import REMOVAL_KIND, REMOVAL_LEDGER
    from .bus_epoch import _epoch_receipt_archive_path
    from .epoch_history import iter_roll_lineage

    removals = root.resolve_relative(REMOVAL_LEDGER)
    removal_identity = None

    def removed(receipt):
        nonlocal removal_identity
        removal_identity = send_prefix._identity(removals)
        rows = jsonl._read_path_records(removals, root.tenant_id, frozenset({REMOVAL_KIND}))
        return any(all(row[field] == receipt[field]
            for field in ("epoch_id", "archive_path", "archive_sha256")) for row in rows)

    lineage = []
    try:
        for receipt, archive in iter_roll_lineage(root, max_records=jsonl.MAX_LEDGER_RECORDS,
                max_bytes=jsonl.MAX_LEDGER_BYTES, report_absent=removed):
            path = _epoch_receipt_archive_path(root, receipt)
            identity = None if archive is None else _archive_identity(path, archive._snapshot)
            lineage.append([path.name, receipt["archive_sha256"], identity])
    except (IntegrityFailure, ProtocolRefusal, OSError) as exc:
        raise send_prefix.CacheMiss() from exc
    if not lineage:
        raise send_prefix.CacheMiss()
    return {"archives": lineage, "removals": removal_identity}


class InboxPrefix(KeyPrefix):
    def __init__(self, root, *, read_only=False, source_revision=None, create=True):
        from .events import EVENT_KINDS
        super().__init__(root, EVENT_KINDS, relative=RELATIVE,
            cache_name=CACHE_NAME, format=FORMAT, folds={"teardown": 1, "archives": 1, "ask_sha256": 1},
            revision={"source": send_prefix._revision() if source_revision is None else source_revision,
                      "reader_version": records.READER_VERSION},
            read_only=read_only, create=create)
        self._next = {}
        self._next_ask = {}
        self._ask_keys = set()
        self._archives = None

    def rebuild(self):
        from .events import validate_event_records
        from .framing import encode_frame
        before = send_prefix._identity(self.path)
        unknown = {}
        rows = jsonl._read_path_records(self.path, self.root.tenant_id,
            self.kinds, unrecognized=unknown)
        validate_event_records(rows)
        if unknown:
            # The compatible native reader still speaks about known rows;
            # this strict KeyPrefix format cannot certify future frames.
            raise send_prefix.CacheMiss()
        data = self.path.read_bytes() if before is not None else b""
        if before != send_prefix._identity(self.path):
            raise IntegrityFailure("ledger_identity_changed_during_read",
                "events changed during inbox prefix validation")
        checked = jsonl._decode_path_records(self.path, self.root.tenant_id,
            self.kinds, data)
        validate_event_records(checked)
        entries, counts, asks = {}, {}, {}
        digest = SHA256()
        if rows:
            entries[send_prefix._key("first", FIRST)] = rows[0]
        self._archives = None
        if rows and rows[0]["kind"] == "bus_epoch_roll_receipt":
            self._archives = _archive_lineage(self.root)
            entries[send_prefix._key("archives", ARCHIVES)] = self._archives
        for position, row in enumerate(rows, 1):
            digest.update(encode_frame(row))
            if row["kind"] == "message_envelope":
                node = row["recipient"]
                ordinal = counts.get(node, 0)
                entries[send_prefix._key("recipient", recipient_key(node, ordinal))] = row
                entries[send_prefix._key("message", row["id"])] = [position, row]
                counts[node] = ordinal + 1
            elif row["kind"] == "message_retracted":
                entries[send_prefix._key("retracted", row["retracted_message_id"])] = row
            elif row["kind"] in records.ASK_RECORD_KINDS:
                question = _ask_thread(row)
                ordinal = asks.get(question, 0)
                entries[send_prefix._key("ask", recipient_key(question, ordinal))] = row
                asks[question] = ordinal + 1
                entries[send_prefix._key("ask-id", row["id"])] = position
                key = _ask_row_key(row)
                if key is not None:
                    entries.setdefault(send_prefix._key("ask-key", key), question)
        self._rebuilt_ask_digest = _digest_state(digest)
        from .seat_teardown_prefix import advance_event_ids
        def put(domain, key, value):
            entries[send_prefix._key(domain, key)] = value
        self._rebuilt_teardown = advance_event_ids(rows, None, 0, put)
        self.rebuild_entries(rows, entries, before, data)

    def _fold(self, rows, prior):
        if not prior:
            return {"teardown": self._rebuilt_teardown, "archives": self._archives is not None,
                    "ask_sha256": self._rebuilt_ask_digest}
        return prior

    def load(self, *, previous=None):
        from .seat_teardown_prefix import validate_event_fold
        super().load(previous=previous)
        validate_event_fold(self)
        digest = _ask_digest(self.payload["folds"]["ask_sha256"])
        count = self.payload["count"]
        if not count <= digest.length <= count * jsonl.MAX_RECORD_BYTES:
            raise send_prefix.CacheMiss()
        rolled = self.payload["folds"]["archives"]
        if type(rolled) is not bool:
            raise send_prefix.CacheMiss()
        self._archives = self.get("archives", ARCHIVES) if rolled else None
        if rolled and self._archives is None:
            raise send_prefix.CacheMiss()
        self.check_sources()
        if rolled:
            self._assert_current()

    def check_sources(self):
        if self._archives is None:
            return
        from .archive_retention import REMOVAL_LEDGER

        try:
            lineage = self._archives["archives"]
            if type(lineage) is not list or not lineage:
                raise send_prefix.CacheMiss()
            removed = self._archives["removals"]
            if removed is not None and removed != send_prefix._identity(
                    self.root.resolve_relative(REMOVAL_LEDGER)):
                raise send_prefix.CacheMiss()
            for name, digest, identity in lineage:
                if (not self._leaf(name).startswith("archive-")
                        or send_prefix._HEX.fullmatch(digest) is None):
                    raise send_prefix.CacheMiss()
                path = self.root.tenant_home / name
                try:
                    observed = _archive_identity(path)
                except FileNotFoundError:
                    observed = None
                if observed != identity:
                    raise send_prefix.CacheMiss()
        except (ProtocolRefusal, IntegrityFailure) as exc:
            raise send_prefix.CacheMiss() from exc

    def positioned_message(self, identity):
        value = super().get("message", identity)
        if value is not None:
            if (type(value) is not list or len(value) != 2 or type(value[0]) is not int
                    or not 1 <= value[0] <= self.payload["count"] or type(value[1]) is not dict
                    or value[1].get("kind") != "message_envelope" or value[1].get("id") != identity):
                raise send_prefix.CacheMiss()
        return value

    def get(self, domain, key):
        if domain == "message":
            value = self.positioned_message(key)
            return None if value is None else value[1]
        return super().get(domain, key)

    def recipient_count(self, recipient):
        return self._ordered_count("recipient", recipient)

    def ask_rows(self, question_id):
        rows = []
        for ordinal in range(self.payload["count"] + 1):
            row = self.get("ask", recipient_key(question_id, ordinal))
            if row is None:
                return rows
            if row["kind"] not in records.ASK_RECORD_KINDS or _ask_thread(row) != question_id:
                raise send_prefix.CacheMiss()
            rows.append(row)
        raise send_prefix.CacheMiss()

    def _ordered_count(self, domain, identity):
        # Recipient ordinal members are immutable and contiguous. Find a
        # local absence bound before binary search so unrelated recipients'
        # append history adds no lookups. The native physical count is only
        # a safety bound; no mutable per-recipient count is cached.
        maximum = self.payload["count"]
        low, high = 0, 1
        while self.get(domain, recipient_key(identity, high)) is not None:
            if high >= maximum:
                raise send_prefix.CacheMiss()
            low, high = high + 1, 2 * high + 1
        while low < high:
            middle = (low + high) // 2
            if self.get(domain, recipient_key(identity, middle)) is None:
                high = middle
            else:
                low = middle + 1
        if self.get(domain, recipient_key(identity, low)) is not None:
            raise send_prefix.CacheMiss()
        return low

    def prepare(self, batch):
        self._next = {row["recipient"]: self.recipient_count(row["recipient"])
            for row in batch if row["kind"] == "message_envelope"}
        questions = {_ask_thread(row) for row in batch if row["kind"] in records.ASK_RECORD_KINDS}
        self._next_ask = {question: self._ordered_count("ask", question) for question in questions}
        keys = {_ask_row_key(row) for row in batch if row["kind"] in records.ASK_RECORD_KINDS}
        keys.discard(None)
        self._ask_keys = {key for key in keys if self.get("ask-key", key) is None}
        self.check_sources()
        self._assert_current()

    def _seal_append(self, identity):
        self.check_sources()
        super()._seal_append(identity)

    def _advance(self, batch, encoded):
        if not self.payload["count"] and batch:
            self.set("first", FIRST, batch[0])
        from .seat_teardown_prefix import advance_event_ids
        self.payload["folds"]["teardown"] = advance_event_ids(batch,
            self.payload["folds"]["teardown"], self.payload["count"], self.set)
        for position, row in enumerate(batch, self.payload["count"] + 1):
            if row["kind"] == "message_envelope":
                node = row["recipient"]
                ordinal = self._next[node]
                self.set("recipient", recipient_key(node, ordinal), row)
                self.set("message", row["id"], [position, row])
                self._next[node] = ordinal + 1
            elif row["kind"] == "message_retracted":
                self.set("retracted", row["retracted_message_id"], row)
            elif row["kind"] in records.ASK_RECORD_KINDS:
                question = _ask_thread(row)
                ordinal = self._next_ask[question]
                self.set("ask", recipient_key(question, ordinal), row)
                self._next_ask[question] = ordinal + 1
                self.set("ask-id", row["id"], position)
                key = _ask_row_key(row)
                if key in self._ask_keys:
                    self.set("ask-key", key, question)
                    self._ask_keys.remove(key)
        digest = _ask_digest(self.payload["folds"]["ask_sha256"])
        for frame in encoded:
            digest.update(frame)
            self.payload["head"] = hashlib.sha256(bytes.fromhex(self.payload["head"]) + frame).hexdigest()
        self.payload["folds"]["ask_sha256"] = _digest_state(digest)
        self.payload["count"] += len(batch)


def _open(root, *, create=True, read_only=False, rebuild=True):
    bank = root.tenant_home / CACHE_NAME
    if (not create or read_only) and not (bank.exists() or bank.is_symlink()):
        return None
    try:
        prefix = InboxPrefix(root, read_only=read_only, create=rebuild)
        try:
            prefix.load()
        except send_prefix._CACHE_ERRORS:
            if read_only or not rebuild:
                return None
            prefix.rebuild()
        return prefix
    except send_prefix._CACHE_ERRORS:
        return None


def _read(root, select, *, read_only=False):
    """Run one selected read under the same source lock as native appends."""
    path, _tenant = jsonl._resolve(root, RELATIVE, write=False)
    lock, lock_relative = jsonl._lock_beside(path, RELATIVE)
    with epoch_guard(root), jsonl._locked_path(lock, exclusive=not read_only, relative=lock_relative):
        prefix = _open(root, read_only=read_only)
        for attempt in range(2):
            if prefix is None:
                break
            try:
                rows = select(prefix)
                if rows is None:  # Dense recipient: prefer the sealed native read below.
                    break
                prefix.check_sources()
                prefix._assert_current()
                return rows
            except send_prefix._CACHE_ERRORS:
                if attempt == 0 and not read_only:
                    try:
                        prefix.rebuild()
                    except send_prefix._CACHE_ERRORS:
                        prefix = None
                else:
                    prefix = None
    # Release the ledger lock before taking the native sealed snapshot;
    # acquiring a second flock descriptor is not a reentrant read.
    # Compatible future kinds remain readable without a strict bank seal.
    from .events import EventLog
    return EventLog(root).event_records(sealed=True)


def _selected(prefix, message_ids):
    first = prefix.get("first", FIRST)
    rows = [] if first is None else [first]
    seen = {row["id"] for row in rows}
    for message_id in message_ids:
        for domain in ("message", "retracted"):
            row = prefix.get(domain, message_id)
            if row is not None and row["id"] not in seen:
                rows.append(row)
                seen.add(row["id"])
    return rows


def replay_frames(root, *, question_id, message_ids):
    """Return the certified physical head and selected live frames, or miss."""
    if not (root.tenant_home / CACHE_NAME).exists():
        return None
    path, _tenant = jsonl._resolve(root, RELATIVE, write=False)
    lock, lock_relative = jsonl._lock_beside(path, RELATIVE)
    with epoch_guard(root), jsonl._locked_path(lock, exclusive=False, relative=lock_relative):
        prefix = _open(root, read_only=True)
        if prefix is None:
            return None
        try:
            first = prefix.get("first", FIRST)
            if (first is None) != (prefix.payload["count"] == 0):
                raise send_prefix.CacheMiss()
            if question_id is None:
                messages = [prefix.positioned_message(identity) for identity in message_ids]
                rows = [row for _position, row in sorted(
                    (match for match in messages if match is not None), key=lambda match: match[0])]
            else:
                rows = prefix.ask_rows(question_id)
            prefix.check_sources()
            prefix._assert_current()
            return first, rows
        except send_prefix._CACHE_ERRORS:
            return None


def observe_ask(root, question_id):
    """Read a bound ask chain without retaining the writer lock while polling."""
    with epoch_guard(root):
        prefix = _open(root, read_only=True)
        if prefix is not None:
            try:
                rows = prefix.ask_rows(question_id)
                prefix.check_sources()
                prefix._assert_current()
                return rows
            except send_prefix._CACHE_ERRORS:
                pass
    return None


def select_ask(root, *, question_id, keys, digest_required):
    """Stage a selection from the existing bank without repairing or creating it."""
    prefix = _open(root, create=False, rebuild=False)
    if prefix is None:
        return None
    try:
        questions = dict.fromkeys([question_id] if question_id is not None else [])
        for kind, key, sender in keys:
            found = prefix.get("ask-key", _ask_key(kind, key, sender))
            if found is not None:
                questions[found] = None
        prior = [row for question in questions for row in prefix.ask_rows(question)]
        positions = {row["id"]: prefix.get("ask-id", row["id"]) for row in prior}
        if any(type(value) is not int for value in positions.values()):
            raise send_prefix.CacheMiss()
        prior.sort(key=lambda row: positions[row["id"]])
        digest = (_ask_digest(prefix.payload["folds"]["ask_sha256"]).hexdigest()
                  if digest_required else None)
        return prefix, prior, digest
    except send_prefix._CACHE_ERRORS:
        return None


def selected_frames(root, message_ids):
    """Exact current envelopes/retractions and physical head for consume.

    IDs are not recipient-filtered: a foreign envelope must still produce
    the native recipient mismatch, rather than becoming an unknown message.
    """
    return _read(root, lambda prefix: _selected(prefix, message_ids))


def recipient_frames(root, recipient, *, read_only=False):
    """Enumerate only this recipient's native envelope order and retractions."""
    # Before building a cold bank, see if this recipient would use it.
    # Sparse recipients still get the index for subsequent reads.
    if not read_only and not (root.tenant_home / CACHE_NAME).exists():
        from .events import EventLog
        frames = EventLog(root).event_records(sealed=True)
        count = sum(row["kind"] == "message_envelope" and row["recipient"] == recipient
                    for row in frames)
        if send_prefix.dense_selection(count, len(frames)):
            return frames

    def select(prefix):
        count = prefix.recipient_count(recipient)
        if send_prefix.dense_selection(count, prefix.payload["count"]):
            return None
        messages = []
        for ordinal in range(count):
            row = prefix.get("recipient", recipient_key(recipient, ordinal))
            if row is None or row.get("kind") != "message_envelope" or row.get("recipient") != recipient:
                raise send_prefix.CacheMiss()
            messages.append(row)
        return _selected(prefix, [row["id"] for row in messages])
    return _read(root, select, read_only=read_only)


def prepare_append(root, relative, kinds, max_bytes, batch, *, prior=None):
    """Prepare only an existing bank under the native event writer lock."""
    from .events import EVENT_KINDS, validate_event_records
    if (Path(relative) != RELATIVE or kinds != frozenset(EVENT_KINDS)
            or max_bytes != jsonl.MAX_RECORD_BYTES):
        return None
    if any(row["kind"] == "bus_epoch_roll_receipt" for row in batch):
        # A new physical anchor changes the archive lineage. Any generic
        # append of one leaves the old bank stale for native recertification.
        return None
    if prior is not None:
        try:
            validate_event_records([*prior, *batch])
        except IntegrityFailure:
            # Generic JSONL authoring did not previously add event-join
            # refusals. Leave its bank stale; a later read must replay and
            # report the native integrity failure instead of sealing it.
            return None
    prefix = _open(root, create=False)
    if prefix is not None:
        try:
            prefix.prepare(batch)
        except send_prefix._CACHE_ERRORS:
            try:
                prefix.rebuild()
                prefix.prepare(batch)
            except send_prefix._CACHE_ERRORS:
                return None
    return prefix


def advance(prefix, batch, encoded, identity):
    if prefix is not None:
        try:
            prefix.appended(batch, encoded, identity)
        except send_prefix._CACHE_ERRORS:
            pass  # Native fsync succeeded; the old identity forces recovery.


def warm(root):
    """Certify a copied event inode outside the measured child."""
    path, _tenant = jsonl._resolve(root, RELATIVE, write=False)
    lock, lock_relative = jsonl._lock_beside(path, RELATIVE)
    with epoch_guard(root), jsonl._locked_path(lock, exclusive=True, relative=lock_relative):
        prefix = _open(root)
        return None if prefix is None else {"identity": prefix.payload["identity"],
            "count": prefix.payload["count"], "head": prefix.payload["head"]}
