"""Attended, local-only publication of strict SSH device qualification."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import shlex
from typing import NamedTuple

from . import cross_ssh, cross_ssh_platform, cross_ssh_qualification
from .copy import register
from .cross_installed import _CONFIG, _directory, _read
from .cross_ssh_qualification import QUALIFICATION
from .errors import DurabilityFailure, FloatiError, ProtocolRefusal


_SURFACE = "cross qualify-ssh; DRAFT-OPUS 2026-12-19"
_FAILED = register("cross.ssh.failed", "SSH check {check} failed. The qualification record is unchanged.", _SURFACE)
_RETRY = register("cross.ssh.retry", "Check the installation and run {command} again.", _SURFACE)
_MISSING = register("cross.ssh.missing", "This release has no test results for your SSH client and platform.", _SURFACE)
_UNKNOWN = register("cross.ssh.unknown", "The record may have changed. Floati could not confirm the save. "
                    "Run {command} again.", _SURFACE)
_DIAL = register("cross.ssh.dial", "This SSH client or mode is unqualified. "
                 "Run {command} on this machine before trying again.", _SURFACE)


def _command(root):
    return "floati cross qualify-ssh --root " + shlex.quote(str(root.path))


def dial_remedy(root):
    return _DIAL.format(command=_command(root))


def refuse(root, check):
    remedy = _MISSING if check == "platform_match" else _RETRY.format(command=_command(root))
    failure = ProtocolRefusal("cross_ssh_qualification_failed", _FAILED.format(check=check), remedy)
    failure.refusal_detail = {"check": check}
    raise failure from None


def client_identity(root):
    executable = cross_ssh._SSH_EXECUTABLE
    try:
        path = Path(executable)
        if executable != "/usr/bin/ssh" or path.resolve(strict=True) != path or not os.access(path, os.X_OK):
            refuse(root, "client_identity")
        before = path.lstat()
        digest = cross_ssh_qualification._client_digest(executable)
        after = path.lstat()
        if digest is None or not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            refuse(root, "client_identity")
        return executable, digest, after.st_dev, after.st_ino, after.st_ctime_ns
    except (OSError, RuntimeError, TypeError):
        refuse(root, "client_identity")


class _Install(NamedTuple):
    directory: tuple
    config: bytes
    previous: bytes | None
    identities: tuple


def _snapshot(fd):
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError
    config = _read(fd, _CONFIG)
    previous = _read(fd, QUALIFICATION)
    identities = []
    for name in (_CONFIG, QUALIFICATION) if previous is not None else (_CONFIG,):
        item = os.stat(name, dir_fd=fd, follow_symlinks=False)
        identities.append((item.st_dev, item.st_ino, item.st_ctime_ns))
    return _Install((info.st_dev, info.st_ino), config, previous, tuple(identities))


def install_identity(root, metadata, config):
    try:
        with _directory(metadata) as fd:
            current = _snapshot(fd)
    except (OSError, FloatiError):
        refuse(root, "install_identity")
    if current.config != config or config is None:
        refuse(root, "install_identity")
    return current


def _stage(fd, name, payload):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    descriptor = os.open(name, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(descriptor, 0o600)
            if stream.write(payload) != len(payload):
                raise OSError
            stream.flush()
            os.fsync(descriptor)
        if _read(fd, name) != payload:
            raise OSError
    except BaseException:
        os.unlink(name, dir_fd=fd)
        raise


def publish_record(root, metadata, initial, client, payload, current):
    """Only replace commits. After that point an error cannot prove absence."""
    committed = False
    try:
        with _directory(metadata) as fd:
            if _snapshot(fd) != initial:
                refuse(root, "install_identity")
            name = None
            try:
                if initial.previous != payload:
                    candidate = ".ssh-qualification-" + secrets.token_hex(16)
                    _stage(fd, candidate, payload)
                    name = candidate
                if client_identity(root) != client:
                    refuse(root, "client_identity")
                if (not current() or not os.path.samestat(os.fstat(fd), metadata.lstat())
                        or _snapshot(fd) != initial):
                    refuse(root, "install_identity")
                if name is not None:
                    if _read(fd, name) != payload:
                        raise OSError
                    os.replace(name, QUALIFICATION, src_dir_fd=fd, dst_dir_fd=fd)
                    committed = True
                    name = None
                os.fsync(fd)
            finally:
                if name is not None:
                    os.unlink(name, dir_fd=fd)
    except (OSError, FloatiError) as exc:
        if committed:
            raise DurabilityFailure("cross_ssh_publication_unknown",
                                    _UNKNOWN.format(command=_command(root))) from None
        if isinstance(exc, ProtocolRefusal) and exc.code == "cross_ssh_qualification_failed":
            raise
        refuse(root, "publish_record")


def qualify_install(root, metadata, config, current):
    initial = install_identity(root, metadata, config)
    client = client_identity(root)
    executable, digest = client[:2]
    check = cross_ssh_platform.failed_check(cross_ssh_platform.profile(executable, digest))
    if check is not None:
        refuse(root, check)
    result = {"modes": ["strict"], "bootstrap": True}
    body = dict(result, schema_version=1, executable=executable, sha256=digest)
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n"
    publish_record(root, metadata, initial, client, payload, current)
    return "ok", result, 0
