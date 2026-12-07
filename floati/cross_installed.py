"""Installed, local-only inventory for the attended stdio configuration."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from hashlib import sha256
import os
import re
import signal
import stat
import sys
from types import SimpleNamespace

from .cross_attended import verified_start
from .cross_gate import GateImage
from .cross_journal import CHECKPOINT, parse_checkpoint
from .cross_keystore import IntentDirectory, ReadOutcome, WriteOutcome
from .errors import ProtocolRefusal
from .framing import decode_frames, encode_frame
from .root import FloatiRoot
from .jsonl import _locked_path
from .quiet_window import NativeHost


_CONFIG = "cross-endpoint.json"
_GATE = "gate-state"
_LIMIT = 256 * 1024
_STORE_INTENTS = "store-intents"  # Teardown measures this after all key removals.


def _refusal():
    return ProtocolRefusal("cross_enable_inventory_unproved", "The installed cross-machine inventory is unproved.")


@contextmanager
def _directory(path):
    """Serialize cooperating roots at the destination, including create and delete."""
    if path.resolve(strict=True) != path:
        raise _refusal()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        # A directory fd cannot be fdopened as a Python stream. The bounded
        # lock needs only fileno; this context owns the directory descriptor.
        handle = SimpleNamespace(fileno=lambda: fd)
        with _locked_path(path, exclusive=True, relative=path.name, _open_handle=lambda: nullcontext(handle)):
            info = os.fstat(fd)
            if (info.st_uid != os.getuid() or info.st_mode & 0o022
                    or not os.path.samestat(info, path.lstat())):
                raise _refusal()
            yield fd
            if not os.path.samestat(info, path.lstat()):
                raise _refusal()
    finally:
        os.close(fd)


def _read(fd, name):
    try:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(source, "rb") as handle:
        info = os.fstat(source)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > _LIMIT):
            raise _refusal()
        payload = handle.read(_LIMIT + 1)
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (len(payload) != info.st_size or info.st_ctime_ns != current.st_ctime_ns
                or not os.path.samestat(info, current)):
            raise _refusal()
        return payload


def _create(fd, name, payload):
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(descriptor)
    os.fsync(fd)


def configured_root(install):
    """Use only the launcher's install and the closed, locally owned configuration."""
    try:
        with _directory(install / ".floati-install") as fd:
            payload = _read(fd, _CONFIG)
        if payload is None:
            raise _refusal()
        row, = decode_frames(payload)
        if (not isinstance(row, dict) or set(row) != {
                "enable_id", "enable_generation", "token", "root", "schema_version", "unit"}
                or type(row["schema_version"]) is not int or row["schema_version"] != 1
                or row["unit"] != "none" or type(row["enable_generation"]) is not int
                or not 1 <= row["enable_generation"] < 2**53 or row["enable_id"] == row["token"]
                or any(not isinstance(row[key], str) or not re.fullmatch("[0-9a-f]{32}", row[key])
                       for key in ("enable_id", "token"))
                or not isinstance(row["root"], str) or encode_frame(row) != payload):
            raise _refusal()
        root = FloatiRoot.open_direct_home(row["root"])
        if str(root.tenant_home) != row["root"]:
            raise _refusal()
        return root, payload
    except (OSError, ValueError, RuntimeError, RecursionError):
        raise _refusal() from None


def observe_stdio(record):
    """A legacy or foreign identity cannot prove a registration inert."""
    token = record.get("start_token")
    pid = record.get("pid")
    syntax = {"linux": r"linux:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[1-9][0-9]*:[0-9]+",
              "darwin": r"darwin:[1-9][0-9]*:[0-9]+:[1-9][0-9]*:[0-9]+"}.get(sys.platform)
    if (record.get("schema_version") != 2 or type(pid) is not int or not 0 < pid < 2**31
            or not syntax or not isinstance(token, str) or not re.fullmatch(syntax, token)):
        return "pending"
    try:
        return "stdio" if NativeHost().matches(pid, token) else "inert"
    except (OSError, ValueError, ProtocolRefusal):
        return "pending"


class InstalledInventory:
    def __init__(self, root, store, install):
        self.root, self.store = root, store
        self.metadata = install / ".floati-install"
        self.cross = root.tenant_home / "cross"
        self.store_intents = IntentDirectory(root.tenant_home)
        self._endpoints = None
        self.launch_config = None

    def _config(self, start):
        verified_start(start)
        if (start["plan"]["root"] != str(self.root.tenant_home)
                or start["plan"]["unit"] != "none" or start["plan"]["listen"]):
            raise _refusal()
        return encode_frame({key: start[key] for key in ("enable_id", "enable_generation", "token")}
                            | {"root": str(self.root.tenant_home), "schema_version": 1, "unit": "none"})

    def expected(self, item, start):
        config = self._config(start)
        if item in ("configuration", "sentinel"):
            return sha256(config).hexdigest()
        return sha256(item.encode("ascii") + b"\0" + config).hexdigest()

    def _file_state(self, item, fd, start):
        config = self._config(start)
        if item in ("configuration", "unit"):
            # The no-unit choice is attested by the installed configuration.
            # A physical unit absence/loadability claim requires its own OS check.
            value = _read(fd, _CONFIG)
            if value is None:
                return "safe_absent"
            return "owned" if value == config else "disputed"
        owner = _read(fd, "gate-owner")
        gate = _read(fd, _GATE)
        if _read(fd, ".gate-state.tmp") is not None:
            return "disputed"
        if gate is None and owner is None:
            return "safe_absent"
        if owner is None or gate is None:
            return "disputed"
        image = GateImage.decode(gate)
        expected_owner = encode_frame({"token": start["token"], "journal_id": image.journal_id})
        if (not re.fullmatch("cross-" + start["enable_id"] + r"-g[1-9][0-9]*", image.journal_id)
                or expected_owner != owner):
            return "disputed"
        return "owned"

    def read(self, item, start, proof):
        if self.expected(item, start) != proof:
            return "disputed", None
        if item in ("configuration", "unit", "gate"):
            with _directory(self.cross if item == "gate" else self.metadata) as fd:
                state = self._file_state(item, fd, start)
        elif item == "sentinel":
            current = self.store.observe("sentinel")
            if current.outcome is ReadOutcome.CONFIRMED_ABSENT:
                state = "safe_absent"
            elif current.outcome is ReadOutcome.PRESENT and current.value == self._config(start):
                state = "owned"
            else:
                state = "disputed"
        elif item == "ballast":
            return self.journal.inspect_enable_ballast(start)
        elif item == _STORE_INTENTS:
            state = self.store_intents.observe()
        else:
            state = "disputed"
        return state, proof if state == "owned" else None

    def create(self, item, start):
        payload = self._config(start)
        if item == "sentinel":
            if self.store.replace(item, None, payload) is not WriteOutcome.APPLIED:
                raise _refusal()
        elif item == "configuration":
            with _directory(self.metadata) as fd:
                _create(fd, _CONFIG, payload)
        elif item == "gate":
            with _directory(self.cross) as fd:
                if self._file_state(item, fd, start) != "safe_absent":
                    raise _refusal()
                journal_id = parse_checkpoint(_read(fd, CHECKPOINT))["journal_id"]
                if not re.fullmatch("cross-" + start["enable_id"] + r"-g[1-9][0-9]*", journal_id):
                    raise _refusal()
                _create(fd, "gate-owner", encode_frame({"token": start["token"], "journal_id": journal_id}))
                _create(fd, _GATE, GateImage.empty(journal_id).encoded())
        else:
            raise _refusal()

    def remove(self, item, start, proof):
        if proof != self.expected(item, start):
            raise _refusal()
        if item == _STORE_INTENTS:
            self.store_intents.remove()
        elif item == "sentinel":
            if self.store.replace(item, self._config(start), None) is not WriteOutcome.APPLIED:
                raise _refusal()
        elif item in ("configuration", "gate"):
            with _directory(self.cross if item == "gate" else self.metadata) as fd:
                if self._file_state(item, fd, start) != "owned":
                    raise _refusal()
                if item == "gate":
                    image = GateImage.decode(_read(fd, _GATE))
                    if image != GateImage.empty(image.journal_id):
                        raise _refusal()
                for name in ((_GATE, "gate-owner") if item == "gate" else (_CONFIG,)):
                    os.unlink(name, dir_fd=fd)
                    os.fsync(fd)
        else:
            raise _refusal()

    def inventory(self, start, records):
        self._config(start)
        endpoints = tuple(row for row in records if row["kind"] == "remote_endpoint_registered")
        if (not any(row.get("phase") == "disable_started" and row.get("enable_id") == start["enable_id"]
                    and row.get("enable_generation") == start["enable_generation"] for row in records)
                or any((row.get("enable_id"), row.get("enable_generation"))
                       != (start["enable_id"], start["enable_generation"]) for row in endpoints)):
            raise _refusal()
        self._endpoints = self._config(start), endpoints
        # Pair or opening material needs its independent owner's full enumeration.
        if any(row["kind"] in {"cross_pair_active", "cross_ceremony_opened"} for row in records):
            raise _refusal()
        return {_STORE_INTENTS: self.expected(_STORE_INTENTS, start)}

    def checks(self, start):
        if self._endpoints is None or self._endpoints[0] != self._config(start):
            return {}
        if self.store.observe("anchor").outcome is not ReadOutcome.CONFIRMED_ABSENT:
            return {}
        for record in self._endpoints[1]:
            if observe_stdio(record) == "stdio" and record["pid"] != os.getpid():
                try:
                    NativeHost().signal(record["pid"], record["start_token"], signal.SIGTERM)
                except (OSError, ProtocolRefusal):
                    pass
        # Signal delivery is not a death receipt. A still-live child or an
        # unreadable identity leaves disable pending for another observation.
        states = [observe_stdio(record) for record in self._endpoints[1]]
        if "stdio" in states:
            return {"no_live_endpoint": False}
        return {"no_live_endpoint": True} if all(state == "inert" for state in states) else {}

    def verify_endpoint(self, record, owner):
        if owner is not self:
            return "pending"
        if self.launch_config is not None:
            with _directory(self.metadata) as fd:
                if _read(fd, _CONFIG) != self.launch_config:
                    return "pending"
        return observe_stdio(record)

    def start_stdio(self):
        from .cross_lan import LanTransport, StdioEndpoint
        from .cross_lan_tls import TlsRuntime

        try:
            token = NativeHost().identity(os.getpid())
        except (OSError, ValueError):
            token = None
        if not token:
            raise ProtocolRefusal("cross_endpoint_unproved", "The native endpoint process is unproved.")
        transport = LanTransport(self.journal, TlsRuntime.current())
        return StdioEndpoint(transport, self.journal, token, owner=self)

    def open_pair_window(self):
        raise ProtocolRefusal("cross_endpoint_unproved", "The live attended pairing window is unproved.")

    def serve_ingress(self, session):
        raise ProtocolRefusal("cross_endpoint_unproved", "The authenticated ingress consumer is unavailable.")
