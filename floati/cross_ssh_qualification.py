"""The installed SSH client, bound to its device qualification record (NET-CROSS-1d).

`<install>/.floati-install/ssh-qualification.json` (0600) names the exact client, the SHA-256
of its bytes, the qualified modes and whether the bootstrap relay is qualified. The attended
device check writes it; Floati only reads it. Each dial re-reads the record and re-hashes the
client, so a client changed since its qualification is refused (design §3.5.1: a version that
does not honour a security-relevant option is unsupported).
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

from .cross_installed import _directory, _read
from .cross_keystore import _trusted_helper
from .errors import ProtocolRefusal


QUALIFICATION = "ssh-qualification.json"
_FIELDS = {"schema_version", "executable", "sha256", "modes", "bootstrap"}
_MODES = {"strict", "delegated"}
_CLIENT_LIMIT = 64 * 1024 * 1024


def _record(metadata):
    try:
        with _directory(Path(metadata)) as fd:
            payload = _read(fd, QUALIFICATION)
        if payload is None:
            return None
        body = json.loads(payload)
    except (OSError, ValueError, ProtocolRefusal):
        # The directory and file checks refuse an exposed or foreign record: not qualified.
        return None
    if (not isinstance(body, dict) or set(body) != _FIELDS or type(body["schema_version"]) is not int
            or body["schema_version"] != 1 or not isinstance(body["executable"], str)
            or not isinstance(body["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", body["sha256"])
            or not isinstance(body["modes"], list) or not body["modes"] or not set(body["modes"]) <= _MODES
            or body["modes"] != sorted(set(body["modes"])) or type(body["bootstrap"]) is not bool
            or json.dumps(body, sort_keys=True, separators=(",", ":")).encode("ascii") + b"\n" != payload):
        return None
    return body


def _client_digest(executable):
    path = Path(executable)
    if not path.is_absolute() or not _trusted_helper(path):
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _CLIENT_LIMIT:
            return None
        digest = sha256()
        while chunk := os.read(descriptor, 1024 * 1024):
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(descriptor)


def qualified(metadata, executable, target, bootstrap):
    """True only when the record names this client, its current bytes, this mode and this phase."""
    from .cross_ssh import SshTarget

    record = _record(metadata)
    if record is None or type(target) is not SshTarget or type(bootstrap) is not bool:
        return False
    mode = "strict" if target.alias is None else "delegated"
    return (record["executable"] == executable and mode in record["modes"]
            and (record["bootstrap"] or not bootstrap) and _client_digest(executable) == record["sha256"])


def installed_ssh_runtime(metadata):
    """The installed SSH client for this install's metadata directory."""
    from .cross_ssh import SshRuntime

    return SshRuntime(lambda executable, target, bootstrap: qualified(metadata, executable, target, bootstrap))
