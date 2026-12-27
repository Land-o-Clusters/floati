"""Compact, source-bound inputs for the exact Doctor health projection.

The native prefix writers already hold the source lock and have checked the
rows that enter this projection. Each published manifest seals the native
generation, frame count and head, plus the ordered chain of compressed pages.
An append rewrites at most its partial page and publishes the new manifest last.
Neither a projection failure nor a damaged projection authorizes a native read.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import hmac
import json
import os
import stat
import zlib

from . import jsonl, send_prefix


PAGE_ROWS = 64
MAX_PAGE = PAGE_ROWS * jsonl.MAX_RECORD_BYTES
MAX_PACK = 2 * jsonl.MAX_LEDGER_BYTES
HEADER_BYTES = 36
MANIFEST = "doctor-mail.json"
PACK = "doctor-mail.bin"
EMPTY_HEAD = bytes(32)


class ProjectionDamaged(send_prefix.CacheMiss):
    """A current projection's bytes differ from its sealed structure."""


def _scope(prefix):
    return prefix._scope() if hasattr(prefix, "_scope") else nullcontext()


def _read(prefix, name, maximum):
    if hasattr(prefix, "_read_at"):
        return prefix._read_at("home", name, maximum)
    send_prefix._directory(prefix.home, create=False)
    return send_prefix._read(prefix.home / name, maximum)


def _write(prefix, name, data):
    if hasattr(prefix, "_atomic_at"):
        prefix._atomic_at("home", name, data, durable=False)
    else:
        send_prefix._directory(prefix.home, create=False)
        send_prefix._atomic(prefix.home / name, data, durable=False)


def _source(payload):
    return {field: payload[field] for field in ("generation", "count", "head")}


def _manifest(prefix, payload):
    raw = _read(prefix, MANIFEST, 2048)
    value = json.loads(raw)
    body = value["body"]
    if send_prefix._bytes(value) != raw or not hmac.compare_digest(
        hmac.digest(prefix.secret, send_prefix._bytes(body), "sha256").hex(), value["seal"]
    ):
        raise ProjectionDamaged()
    if body["source"] != _source(payload):
        raise send_prefix.CacheMiss()
    tail = bytes.fromhex(body["tail"])
    size, offset = body["size"], body["tail_offset"]
    if (len(tail) != 32 or type(size) is not int or type(offset) is not int
            or not 0 <= offset <= size <= MAX_PACK
            or (payload["count"] and offset == size)
            or (not payload["count"] and (size or tail != EMPTY_HEAD))):
        raise ProjectionDamaged()
    return body, tail


def _pack(previous, rows):
    compressed = zlib.compress(send_prefix._bytes(rows))
    return previous + len(compressed).to_bytes(4, "big") + compressed


def _unpack(raw, count):
    try:
        if not HEADER_BYTES < len(raw) <= HEADER_BYTES + MAX_PAGE + 4096:
            raise ProjectionDamaged()
        if int.from_bytes(raw[32:HEADER_BYTES], "big") != len(raw) - HEADER_BYTES:
            raise ProjectionDamaged()
        decoder = zlib.decompressobj()
        data = decoder.decompress(raw[HEADER_BYTES:], MAX_PAGE + 1)
        if len(data) > MAX_PAGE or not decoder.eof or decoder.unused_data:
            raise ProjectionDamaged()
        rows = json.loads(data)
        if type(rows) is not list or len(rows) != count:
            raise ProjectionDamaged()
        return raw[:32], rows
    except (zlib.error, ValueError) as error:
        raise ProjectionDamaged() from error


def _compact(row, events):
    if events:
        if row["kind"] != "message_envelope":
            return None
        return [row["id"], row["timestamp"], row["recipient"], row.get("worker_session_id")]
    return [row["kind"], row["timestamp"], row["item_ids"]]


def refresh(prefix, rows, *, previous=None):
    """Publish only after the native source checkpoint succeeds."""
    try:
        with _scope(prefix):
            _refresh(prefix, rows, previous)
    except send_prefix._CACHE_ERRORS:
        # The source checkpoint and the normal indexes remain authoritative.
        # A failed or interrupted refresh cannot validate the new source head.
        pass


def _refresh(prefix, rows, previous):
    source = _source(prefix.payload)
    count = 0 if previous is None else previous["count"]
    if count + len(rows) != source["count"]:
        raise send_prefix.CacheMiss()
    event_bank = getattr(prefix, "bank", None)
    bank_size = None if event_bank is None else event_bank.lstat().st_size
    pending = [_compact(row, event_bank is not None) for row in rows]
    if previous is None:
        data, tail, offset = _encode_pages(pending, EMPTY_HEAD, 0)
        size = len(data)
        _write(prefix, PACK, data)
    else:
        manifest, tail = _manifest(prefix, previous)
        if manifest["bank_size"] != bank_size:
            raise ProjectionDamaged()
        size, offset, tail = _extend_pack(prefix, manifest, tail, count, pending)
    body = {"source": source, "tail": tail.hex(), "bank_size": bank_size,
            "size": size, "tail_offset": offset}
    seal = hmac.digest(prefix.secret, send_prefix._bytes(body), "sha256").hex()
    _write(prefix, MANIFEST, send_prefix._bytes({"body": body, "seal": seal}))


def _encode_pages(rows, tail, start):
    data = bytearray()
    offset = start
    for index in range(0, len(rows), PAGE_ROWS):
        page = _pack(tail, rows[index:index + PAGE_ROWS])
        offset = start + len(data)
        data.extend(page)
        tail = hashlib.sha256(page).digest()
    if start + len(data) > MAX_PACK:
        raise ProjectionDamaged()
    return bytes(data), tail, offset


def _extend_pack(prefix, manifest, tail, prior_count, rows):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(prefix, "_read_at"):
        prefix._check_directories()
        descriptor = os.open(PACK, flags, dir_fd=prefix._io["home"])
    else:
        send_prefix._directory(prefix.home, create=False)
        descriptor = os.open(prefix.home / PACK, flags)
    with os.fdopen(descriptor, "r+b") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != manifest["size"]):
            raise ProjectionDamaged()
        start = info.st_size
        used = prior_count % PAGE_ROWS
        if used:
            start = manifest["tail_offset"]
            length = info.st_size - start
            if length > HEADER_BYTES + MAX_PAGE + 4096:
                raise ProjectionDamaged()
            stream.seek(start)
            page = stream.read(length)
            if hashlib.sha256(page).digest() != tail:
                raise ProjectionDamaged()
            tail, pending = _unpack(page, used)
            rows = pending + rows
        data, tail, offset = _encode_pages(rows, tail, start)
        stream.seek(start)
        stream.write(data)
        size = start + len(data)
        stream.truncate(size)
    return size, offset, tail


def read(prefix):
    """Read exact health inputs without walking the original historical nodes."""
    with _scope(prefix):
        body, tail = _manifest(prefix, prefix.payload)
        bank = getattr(prefix, "bank", None)
        if bank is not None:
            from .send_bank import _open
            try:
                descriptor, info = _open(bank)
            except (OSError, send_prefix.CacheMiss) as error:
                raise ProjectionDamaged() from error
            os.close(descriptor)
            if info.st_size != body["bank_size"]:
                raise ProjectionDamaged()
        try:
            data = _read(prefix, PACK, body["size"])
        except (OSError, send_prefix.CacheMiss) as error:
            raise ProjectionDamaged() from error
        rows, position, last = [], 0, 0
        previous = EMPTY_HEAD
        count = prefix.payload["count"]
        while len(rows) < count:
            last = position
            end = position + HEADER_BYTES
            end += int.from_bytes(data[position + 32:end], "big")
            page = data[position:end]
            linked, decoded = _unpack(page, min(count - len(rows), PAGE_ROWS))
            if linked != previous:
                raise ProjectionDamaged()
            previous = hashlib.sha256(page).digest()
            rows.extend(decoded)
            position = end
        if (previous != tail or position != len(data) or position != body["size"]
                or last != body["tail_offset"]):
            raise ProjectionDamaged()
        return rows
