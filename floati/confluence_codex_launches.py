"""Closed Confluence projection of authenticated native Codex starts."""

from datetime import datetime
import errno
import json
import os
from pathlib import Path
import stat
import tempfile

from .adhoc_journal import AdhocJournal, JOURNAL_KINDS
from .adhoc_records import CODEX_PERMISSION, PROFILE_RELATIVE
from .bus_epoch import _acquire_epoch_descriptor
from .errors import FloatiError
from .jsonl import read_records_sealed_snapshot

LAUNCHES_BASENAME = "codex-launches.json"
_MAX_RECORDS = 10_000
_MAX_BYTES = 16 * 1024 * 1024


def _document(records, complete):
    return {"schema_version": 0, "kind": "codex_headless_launch_projection",
            "complete": complete, "records": records}


def _project_launch(admission, opened, profile):
    launcher = admission["evidence"].get("native_launcher")
    if opened is None or profile is None or launcher is None:
        return None
    coordinate = opened["evidence"]["provider_coordinate"]
    cwd = profile["workspace"]
    requested, observed = admission["timestamp"], opened["timestamp"]
    if (profile["adapter"] != "codex" or profile["digest"] != admission["profile_digest"]
            or coordinate["provider"] != "codex_local"
            or coordinate["session_id"] == launcher["sender_native_session_id"]
            or datetime.fromisoformat(requested.replace("Z", "+00:00"))
            > datetime.fromisoformat(observed.replace("Z", "+00:00"))):
        return None
    return {
        "schema_version": 0, "kind": "codex_headless_launch", "id": opened["id"],
        "dispatch_message_id": admission["envelope_id"], "launcher_record_id": launcher["id"],
        "launcher_node_id": launcher["sender_node_id"], "launcher_provider": launcher["sender_provider"],
        "launcher_session_id": launcher["sender_native_session_id"],
        "child_session_id": coordinate["session_id"], "cwd": cwd,
        "launch_requested_at": requested, "launch_observed_at": observed,
    }


def codex_launch_projection_bytes(root):
    return codex_launch_snapshot(root)[0]


def codex_launch_snapshot(root):
    """Return launch bytes, source state, candidate count and private slot joins."""
    # Seal the journal first: every profile referenced in that snapshot must
    # already have been committed, and profiles are immutable.
    try:
        journal = read_records_sealed_snapshot(root, AdhocJournal.relative_path, allowed_kinds=JOURNAL_KINDS)
        admissions, opened = AdhocJournal._project_history(journal)
        profiles = read_records_sealed_snapshot(root, PROFILE_RELATIVE, allowed_kinds={"adhoc_profile_record"})
    except (FloatiError, OSError):
        return _encode_projection([], False), "invalid", 0, []
    by_profile = {profile["id"]: profile for profile in profiles}
    reserved = {row["dispatch_id"] for row in journal if row["phase"] == "spawn_reserved"}
    records = []
    children = []
    status = "ready"
    count = 0
    for dispatch_id, admission in admissions.items():
        dispatch = admission["dispatch"]
        if (dispatch["operation"] != "start" or dispatch["permission"] != CODEX_PERMISSION
                or (dispatch_id not in opened and dispatch_id not in reserved)):
            continue
        count += 1
        profile = by_profile.get(admission["profile_id"])
        record = _project_launch(admission, opened.get(dispatch_id), profile)
        if record is None:
            if dispatch_id in opened:
                status = "invalid"
            elif status == "ready":
                status = "pending"
            continue
        records.append(record)
        children.append((record, profile))
        if len(records) > _MAX_RECORDS:
            return _encode_projection([], False), "over_budget", count, []
    data = _projection_data(records, status == "ready")
    if len(data) > _MAX_BYTES:
        return _encode_projection([], False), "over_budget", count, []
    return data, status, count, children


def _encode_projection(records, complete):
    data = _projection_data(records, complete)
    if len(data) > _MAX_BYTES:
        return _encode_projection([], False)
    return data


def _projection_data(records, complete):
    return (json.dumps(_document(records, complete), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def _stage_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def publish_bundle_files(out, data, sidecars):
    """Publish private files. A None sidecar retires that sibling."""
    with tempfile.TemporaryDirectory(prefix=".confluence-", dir=out.parent) as staging:
        stage = Path(staging)
        primary = stage / "bundle"
        _stage_private(primary, data)
        if not sidecars:
            os.replace(primary, out)
            return
        for name, content in sidecars.items():
            if content is not None:
                _stage_private(stage / name, content)
        descriptor = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _acquire_epoch_descriptor(descriptor, exclusive=True, use_turnstile=False)
            _publish_generation(out, primary, sidecars, stage, descriptor)
        finally:
            os.close(descriptor)


def _publish_generation(out, primary, sidecars, stage, descriptor):
    previous = {}
    try:
        for name in sidecars:
            sidecar = out.with_name(name)
            backup = stage / ("previous-" + name)
            try:
                if stat.S_ISDIR(sidecar.lstat().st_mode):
                    raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(sidecar))
                os.replace(sidecar, backup)
            except FileNotFoundError:
                continue
            previous[sidecar] = backup
        os.fsync(descriptor)
        os.replace(primary, out)
    except OSError:
        for sidecar, backup in previous.items():
            os.replace(backup, sidecar)
        if previous:
            os.fsync(descriptor)
        raise
    # Each new sidecar follows its primary. Interruption leaves the remaining
    # siblings absent, and consumers can verify the published generation.
    os.fsync(descriptor)
    for name, content in sidecars.items():
        if content is not None:
            os.replace(stage / name, out.with_name(name))
            os.fsync(descriptor)
