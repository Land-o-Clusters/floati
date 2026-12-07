"""Bounded, receipt-bound projection of private headless Codex rollouts."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import os
import re
import stat

from .adhoc_records import PROVIDER_STATE_DIRECTORY
from .bus_epoch import _require_owned_epoch_guard, _selected_member_identity
from .framing import _exact_object
from .ids import uuid7_hex

ACTIVITY_BASENAME = "codex-activity.json"
MAX_CHILDREN = 64
MAX_INPUT_BYTES = 16 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024
MAX_EVENTS = 4096
MAX_ENTRIES = 16384
MAX_AGE = timedelta(days=30)
PENDING_AGE = timedelta(minutes=2)
_VALID_FOR = timedelta(hours=1)
_CLOCK_SKEW = timedelta(minutes=1)
_EVENTS = {
    "task_started", "retry_attempt", "skill_invoked",
    "compact_started", "compact_completed", "compact_boundary", "task_complete", "token_count",
}
_COMPACTION_ALIASES = {f"compaction_{phase}": f"compact_{phase}"
                       for phase in ("started", "completed", "boundary")}
_COUNTERS = ("input_tokens", "cached_input_tokens", "output_tokens",
             "reasoning_output_tokens", "total_tokens")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_STAMP = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                    r"(?:\.([0-9]{1,9}))?(Z|[+-][0-2][0-9]:[0-5][0-9])")
_ROLLOUT_DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}-[0-9]{2}-[0-9]{2}"
_STATES = ("ready", "pending", "missing", "stale", "invalid", "over_budget")


class _Unavailable(Exception):
    pass


def _charge(budget, category, amount, limit):
    budget[category] += amount
    if budget[category] > limit:
        raise _Unavailable("over_budget")


def _time(value):
    match = _STAMP.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise _Unavailable("invalid")
    whole, fraction, offset = match.groups()
    micros = (fraction or "").ljust(6, "0")[:6]
    return datetime.fromisoformat(f"{whole}.{micros}{offset.replace('Z', '+00:00')}")


@contextmanager
def _member(parent, name, *, directory, expected=None):
    before = os.stat(name, dir_fd=parent, follow_symlinks=False)
    identity = _selected_member_identity(before)
    ordinary = stat.S_ISDIR(before.st_mode) if directory else (
        stat.S_ISREG(before.st_mode) and before.st_nlink == 1)
    if (not ordinary or before.st_uid != os.geteuid() or before.st_dev != os.fstat(parent).st_dev
            or (expected is not None and expected != identity[:len(expected)])):
        raise _Unavailable("invalid")
    flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
    try:
        fd = os.open(name, flags, dir_fd=parent)
        try:
            if _selected_member_identity(os.fstat(fd)) != identity:
                raise _Unavailable("invalid")
            yield fd, identity
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (_selected_member_identity(os.fstat(fd)) != identity
                    or _selected_member_identity(current) != identity):
                raise _Unavailable("invalid")
        finally:
            os.close(fd)
    except FileNotFoundError as exc:
        raise _Unavailable("invalid") from exc


def _matches(parent, name_pattern, budget, depth=0):
    digits = (4, 2, 2)
    with os.scandir(parent) as entries:
        for entry in entries:
            _charge(budget, "entries", 1, MAX_ENTRIES)
            name = entry.name
            if depth == len(digits):
                if name_pattern.fullmatch(name):
                    status = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    yield ((name, _selected_member_identity(status)),)
            elif len(name) == digits[depth] and name.isascii() and name.isdecimal():
                with _member(parent, name, directory=True) as (child, identity):
                    for tail in _matches(child, name_pattern, budget, depth + 1):
                        yield ((name, identity), *tail)


def _rollout_bytes(sessions, session, budget):
    pattern = re.compile(rf"rollout-{_ROLLOUT_DATE}-{re.escape(session)}\.jsonl")
    match = None
    try:
        for path in _matches(sessions, pattern, budget):
            if match is not None:
                raise _Unavailable("invalid")
            match = path
        if match is None:
            return None
        with ExitStack() as opened:
            parent = sessions
            for name, identity in match[:-1]:
                parent, _ = opened.enter_context(_member(parent, name, directory=True, expected=identity))
            name, identity = match[-1]
            fd, _ = opened.enter_context(_member(parent, name, directory=False, expected=identity))
            size = os.fstat(fd).st_size
            _charge(budget, "bytes", size, MAX_INPUT_BYTES)
            with os.fdopen(os.dup(fd), "rb") as stream:
                data = stream.read(size + 1)
            if len(data) != size:
                raise _Unavailable("invalid")
            return data
    except FileNotFoundError as exc:
        raise _Unavailable("invalid") from exc


def _token_usage(value):
    if not isinstance(value, dict):
        raise _Unavailable("invalid")
    counters = {key: value.get(key) for key in _COUNTERS}
    if any(type(count) is not int or not 0 <= count < 2**63 for count in counters.values()):
        raise _Unavailable("invalid")
    return counters


def _event(kind, stamp, payload):
    event = {"kind": kind, "timestamp": stamp}
    if kind in ("task_started", "retry_attempt"):
        turn = payload.get("turn_id")
        if turn is not None or kind == "task_started":
            if not isinstance(turn, str) or not _UUID.fullmatch(turn):
                raise _Unavailable("invalid")
            event["turn_id"] = turn
    elif kind == "task_complete" and type(payload.get("succeeded")) is bool:
        event["succeeded"] = payload["succeeded"]
    elif kind == "token_count":
        info = payload.get("info")
        if info is None:
            return None  # Codex also emits rate-limit-only rows.
        if not isinstance(info, dict):
            raise _Unavailable("invalid")
        event["last_token_usage"] = _token_usage(info.get("last_token_usage"))
        if info.get("total_token_usage") is not None:
            event["total_token_usage"] = _token_usage(info["total_token_usage"])
    return event


def _event_identity(event):
    kind = event["kind"]
    if kind == "task_started":
        return kind, event["turn_id"]
    if kind == "token_count" and "total_token_usage" in event:
        return kind, tuple(event["total_token_usage"].values()), tuple(event["last_token_usage"].values())
    return kind, json.dumps(event, sort_keys=True)


def _project_rollout(data, launch, now, budget):
    if not data or not data.endswith(b"\n"):
        raise _Unavailable("pending")
    started = None
    seen, events = set(), []
    for line in BytesIO(data):
        row = json.loads(line.decode("utf-8"), object_pairs_hook=_exact_object)
        if not isinstance(row, dict):
            raise _Unavailable("invalid")
        payload = row.get("payload")
        if started is None:
            if (row.get("type") != "session_meta" or not isinstance(payload, dict)
                    or payload.get("id") != launch["child_session_id"]):
                raise _Unavailable("invalid")
            started = row.get("timestamp")
            began = _time(started)
            if began < now - MAX_AGE:
                raise _Unavailable("stale")
            if (began < _time(launch["launch_requested_at"]) - _CLOCK_SKEW
                    or began > now + _CLOCK_SKEW):
                raise _Unavailable("invalid")
        elif row.get("type") == "event_msg":
            if not isinstance(payload, dict) or not isinstance(payload.get("type"), str):
                raise _Unavailable("invalid")
            kind = _COMPACTION_ALIASES.get(payload["type"], payload["type"])
            if kind not in _EVENTS:
                continue
            stamp = row.get("timestamp")
            at = _time(stamp)
            if at < began:
                continue  # Earlier timestamps belong to imported/replayed history.
            if at > now + _CLOCK_SKEW:
                raise _Unavailable("invalid")
            event = _event(kind, stamp, payload)
            if event is not None:
                key = _event_identity(event)
                if key not in seen:
                    _charge(budget, "events", 1, MAX_EVENTS)
                    seen.add(key)
                    events.append(event)
    return started, events


def _child(root_fd, launch, profile, now, budget):
    session = launch["child_session_id"]
    record = {"launch_id": launch["id"], "session_id": session,
              "status": "ready", "started_at": None, "events": []}
    try:
        age = now - _time(launch["launch_observed_at"])
        if age > MAX_AGE:
            raise _Unavailable("stale")
        if age < -_CLOCK_SKEW:
            raise _Unavailable("invalid")
        pin = profile["filesystem_bindings"]["provider_state"]
        with _member(root_fd, PROVIDER_STATE_DIRECTORY.name, directory=True) as (family, _):
            with _member(family, profile["id"], directory=True, expected=(pin["dev"], pin["ino"])) as (slot, _):
                with _member(slot, "sessions", directory=True) as (sessions, _):
                    data = _rollout_bytes(sessions, session, budget)
        if data is None:
            raise FileNotFoundError
        record["started_at"], record["events"] = _project_rollout(data, launch, now, budget)
    except FileNotFoundError:
        record["status"] = "pending" if age <= PENDING_AGE else "missing"
    except _Unavailable as exc:
        if str(exc) == "over_budget":
            raise
        record["status"] = str(exc)
    except (OSError, ValueError, OverflowError, RecursionError):
        record["status"] = "invalid"
    return record


def _json_bytes(document):
    return (json.dumps(document, separators=(",", ":")) + "\n").encode("utf-8")


def project_activity(root, launch_snapshot, enabled):
    summary = {"opt_in": enabled, "status": "disabled", "generation": uuid7_hex()}
    if not enabled:
        return summary, None
    _, status, count, children = launch_snapshot
    now = datetime.now(timezone.utc)
    records = []
    try:
        if count > MAX_CHILDREN or status == "over_budget":
            raise _Unavailable("over_budget")
        budget = {"entries": 0, "bytes": 0, "events": 0}
        root_fd = _require_owned_epoch_guard(root).descriptor
        for launch, profile in children:
            records.append(_child(root_fd, launch, profile, now, budget))
        _require_owned_epoch_guard(root)
        status = max((status, *(row["status"] for row in records)), key=_STATES.index)
    except _Unavailable as exc:
        if str(exc) != "over_budget":
            raise
        status, records = "over_budget", []
    result = {"schema_version": 0, "kind": "codex_headless_activity_projection",
              "observed_at": now.isoformat(), "valid_until": (now + _VALID_FOR).isoformat(),
              "records": records}
    projected = {**result, **summary, "status": status, "complete": status == "ready"}
    # Digests add a fixed width regardless of the encoded bundle and launch content.
    if len(_encode(projected, "0" * 64, "0" * 64)) > MAX_OUTPUT_BYTES:
        status, result["records"] = "over_budget", []
    summary["status"] = status
    return summary, {**result, **summary, "complete": status == "ready"}


def encode_activity(activity, bundle, launches):
    return _encode(activity, sha256(bundle).hexdigest(), sha256(launches).hexdigest())


def _encode(activity, bundle_digest, launches_digest):
    return _json_bytes({**activity, "bundle_sha256": bundle_digest, "launches_sha256": launches_digest})
