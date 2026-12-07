"""Export one named epoch's exact member bytes. Removal testimony is absence."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import hashlib
import os
import stat
from pathlib import Path

from .archive_container import _parent
from .archive_retention import iter_roll_receipts, removed_epoch_ids
from .bus_epoch import (
    _archive_facts_from_payloads,
    _epoch_receipt_archive_path,
    _read_epoch_archive_payloads,
)
from .errors import IntegrityFailure, ProtocolRefusal
from .purge import _rename_exclusive_at

NO_RESULT = 32


def _refuse(detail):
    return ProtocolRefusal("archive_backup_refused", detail,
                           remedy="choose an absent directory outside the fleet root")


def _no_result(epoch_id, detail):
    return "no_result", {"code": "epoch_not_retained", "detail": detail, "epoch_id": epoch_id}, NO_RESULT


def _destination_path(root, destination):
    if not destination.is_absolute():
        raise _refuse("backup directory must be absolute")
    if destination.exists() or destination.is_symlink():
        raise _refuse("backup directory must be absent")
    resolved = destination.resolve()
    if resolved.is_relative_to(root.tenant_home.resolve()):
        raise _refuse("backup directory must be outside the fleet root")
    return resolved


def _write_member(stage_fd, relative, raw):
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise _refuse("archive member path is not a contained relative name")
    with ExitStack() as opened:
        parent_fd = stage_fd
        for component in path.parts[:-1]:
            try:
                os.mkdir(component, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            parent_fd = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                dir_fd=parent_fd)
            opened.callback(os.close, parent_fd)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(path.name, flags, 0o600, dir_fd=parent_fd), "wb") as output:
            output.write(raw)


def _discard_stage(parent_fd, stage, stage_fd):
    # Never remove a different directory that has taken the temporary name.
    if not os.path.samestat(os.fstat(stage_fd), os.stat(
            stage, dir_fd=parent_fd, follow_symlinks=False)):
        return
    for _path, dirs, files, directory_fd in os.fwalk(".", topdown=False, dir_fd=stage_fd):
        for name in files:
            os.unlink(name, dir_fd=directory_fd)
        for name in dirs:
            os.rmdir(name, dir_fd=directory_fd)
    os.rmdir(stage, dir_fd=parent_fd)


def _publish(root, destination, resolved, payloads):
    digest = hashlib.sha256()
    try:
        with _parent(resolved) as (parent_fd, name, check_parent):
            stage = name + ".partial"
            os.mkdir(stage, mode=0o700, dir_fd=parent_fd)
            stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                               dir_fd=parent_fd)
            published = False
            try:
                for relative, _plane, raw in payloads:
                    _write_member(stage_fd, relative, raw)
                    digest.update(relative.encode("utf-8") + b"\0" + raw)
                if _destination_path(root, destination) != resolved:
                    raise _refuse("backup directory changed before publication")
                check_parent()
                if not os.path.samestat(os.fstat(stage_fd), os.stat(
                        stage, dir_fd=parent_fd, follow_symlinks=False)):
                    raise _refuse("backup staging directory changed before publication")
                _rename_exclusive_at(parent_fd, stage, parent_fd, name)
                published = True
            finally:
                try:
                    if not published:
                        _discard_stage(parent_fd, stage, stage_fd)
                finally:
                    os.close(stage_fd)
    except (OSError, RuntimeError, IntegrityFailure) as exc:
        raise _refuse("backup destination or staging directory is unavailable or changed") from exc
    return digest.hexdigest()


def export_epoch(root, epoch_id, destination):
    """Copy selected member bytes of one retained epoch into an absent directory."""
    destination = Path(destination)
    try:
        resolved = _destination_path(root, destination)
    except (OSError, RuntimeError) as exc:
        raise _refuse("backup destination cannot be resolved") from exc
    if epoch_id in removed_epoch_ids(root):
        return _no_result(epoch_id, "removal testimony records this epoch as expired")
    receipt = next((row for row in iter_roll_receipts(root) if row.get("epoch_id") == epoch_id), None)
    if receipt is None:
        return _no_result(epoch_id, "no retained epoch matches this identifier")
    archive = _epoch_receipt_archive_path(root, receipt)
    if not archive.exists():
        raise IntegrityFailure("epoch_archive_missing",
                               "retained epoch bytes are absent without removal testimony")
    payloads, snapshot = _read_epoch_archive_payloads(archive)
    facts = _archive_facts_from_payloads(payloads)
    if any(receipt.get(field) != value for field, value in facts.items()):
        raise IntegrityFailure("epoch_receipt_archive_invalid",
                               "completed roll receipt facts do not match its archive")
    representation = "compressed" if stat.S_ISREG(snapshot[0][2].st_mode) else "legacy"
    digest = _publish(root, destination, resolved, payloads)
    return "ok", {"epoch_id": epoch_id, "representation": representation,
                  "member_count": len(payloads), "output_sha256": digest,
                  "archive_sha256": facts["archive_sha256"]}, 0


def register_cli(commands):
    backup = commands.add_parser("backup", floati_mcp_exposure="never")
    backup.add_argument("directory", metavar="DIR")
    backup.add_argument("--root", required=True, metavar="ROOT")
    backup.add_argument("--epoch", required=True, dest="epoch_id", metavar="EPOCH_ID")
    backup.set_defaults(handler=_handle)


def _handle(args):
    from .cli import _root
    return export_epoch(_root(args.root), args.epoch_id, Path(args.directory).expanduser())
