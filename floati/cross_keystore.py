"""Independent cross-store observations and ordered replacement.

The fixture can model a helper whose result is unresolved across invocations.
Platform helpers use private pipes. R8.2 qualification is required before
either installed helper can be used to issue a production replacement.
"""
from __future__ import annotations

from base64 import b64decode, b64encode
from dataclasses import dataclass, field
from enum import Enum
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from threading import Lock, RLock
from typing import Protocol

from .cross_anchor import OutstandingWrite
from .errors import ProtocolRefusal


class ReadOutcome(Enum):
    PRESENT = "present"
    CONFIRMED_ABSENT = "confirmed_absent"
    LOCKED = "locked"
    UNREACHABLE = "unreachable"
    OUTSTANDING = "outstanding"
    UNKNOWN = "unknown"


class WriteOutcome(Enum):
    APPLIED = "applied"
    UNAPPLIED = "unapplied"
    OUTSTANDING = "outstanding"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Observation:
    outcome: ReadOutcome
    value: object = field(default=None, repr=False)


class KeyStore(Protocol):
    def observe(self, slot: str) -> Observation:
        """Read a fixed root-scoped item, with no secret in diagnostics."""

    def replace(self, slot: str, expected: object, successor: object) -> WriteOutcome:
        """Issue an ordered, exact expected-value replacement."""


_SLOT = re.compile(r"(?:anchor|sentinel|quota-migration|pair/[0-9a-f]{32})\Z")
_SERVICE = "floati-cross"


def _verify_slot(slot):
    if not isinstance(slot, str) or not _SLOT.fullmatch(slot):
        raise ValueError("invalid cross store slot")


class _JournalSlot:
    def __init__(self, store: KeyStore, slot: str):
        self.store = store
        self.slot = slot

    def read(self):
        current = self.store.observe(self.slot)
        if current.outcome is ReadOutcome.PRESENT:
            return current.value
        if current.outcome is ReadOutcome.CONFIRMED_ABSENT:
            return None
        if current.outcome is ReadOutcome.OUTSTANDING:
            return OutstandingWrite()
        raise OSError("independent store evidence is unavailable")

    def compare_and_set(self, expected, successor):
        return self.store.replace(self.slot, expected, successor) is WriteOutcome.APPLIED


class FixtureStore:
    """Root-scoped fixture with one outstanding operation across all slots."""

    def __init__(self):
        self._items = {}
        self._pending = None
        self._next = WriteOutcome.APPLIED
        self._anchor_issued = False
        self._lock = Lock()
        self._provenance_lock = RLock()
        self._journal_established = False
        self.anchor = _JournalSlot(self, "anchor")
        self.quota = _JournalSlot(self, "quota-migration")

    def observe(self, slot):
        _verify_slot(slot)
        with self._lock:
            if self._pending is not None:
                outcome = self._pending[0]
                return Observation(ReadOutcome(outcome.value))
            if slot in self._items:
                return Observation(ReadOutcome.PRESENT, self._items[slot])
            return Observation(ReadOutcome.CONFIRMED_ABSENT)

    def interrupt_next(self, outcome):
        with self._lock:
            self._next = outcome

    def exclude(self, root):
        return self._provenance_lock

    def read(self, root):
        """Fixture provenance lives outside the restored journal image."""
        with self._provenance_lock, self._lock:
            return "established" if self._journal_established or self._anchor_issued else "never_established"

    def mark_established(self, root):
        with self._provenance_lock:
            self._journal_established = True
            return True

    def prove_unbound(self):
        """A provisional journal can be adopted only before store authority was issued."""
        with self._lock:
            return not self._anchor_issued and self._pending is None and not self._items

    def _apply(self, slot, successor):
        if successor is None:
            self._items.pop(slot, None)
        else:
            self._items[slot] = successor

    def replace(self, slot, expected, successor, *, outcome=None):
        _verify_slot(slot)
        with self._lock:
            if self._pending is not None:
                return self._pending[0]
            if self._items.get(slot) != expected:
                return WriteOutcome.UNAPPLIED
            result = self._next if outcome is None else outcome
            self._next = WriteOutcome.APPLIED
            if slot == "anchor" and successor is not None:
                self._anchor_issued = True
            if result is WriteOutcome.APPLIED:
                self._apply(slot, successor)
            elif result in {WriteOutcome.OUTSTANDING, WriteOutcome.UNKNOWN}:
                self._pending = result, slot, successor
            return result

    def settle(self, *, applied):
        with self._lock:
            if self._pending is None:
                raise ValueError("there is no outstanding store operation")
            _, slot, successor = self._pending
            if applied:
                self._apply(slot, successor)
            self._pending = None


def _trusted_helper(path):
    try:
        metadata = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022


def _wire(value):
    return b64encode(value).decode("ascii")


def _decode(stdout):
    wire = stdout.removesuffix(b"\n")
    try:
        value = b64decode(wire, validate=True)
    except ValueError:
        return Observation(ReadOutcome.UNKNOWN)
    if not value or _wire(value).encode("ascii") != wire:
        return Observation(ReadOutcome.UNKNOWN)
    return Observation(ReadOutcome.PRESENT, value)


def _unavailable():
    return ProtocolRefusal("cross_key_store_unavailable", "The cross-machine key store is unavailable or unqualified.")


_ABSENT = "absent"
_KILLED = object()


class IntentDirectory:
    """One root's private intent directory and its creation evidence."""

    def __init__(self, tenant_home):
        self.path = tenant_home / "cross-keystore"
        self.owner = tenant_home / "cross-keystore.owner"
        self.namespace = sha256(os.fsencode(tenant_home)).hexdigest()

    def ensure(self):
        try:
            self.path.lstat()
        except FileNotFoundError:
            # An owner file without its directory can be a pending closeout.
            if os.path.lexists(self.owner):
                return False
            try:
                self.path.mkdir(mode=0o700)
            except FileExistsError:
                return False
            info = self.path.lstat()
            record = {"namespace": self.namespace, "device": info.st_dev, "inode": info.st_ino}
            descriptor = os.open(self.owner, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(json.dumps(record, sort_keys=True).encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            _sync_directory(self.path.parent)
        state, directory, _ = self._identity()
        return state == "owned" and directory is not None

    def _identity(self, *, empty=False):
        try:
            directory = self.path.lstat()
        except FileNotFoundError:
            directory = None
        try:
            descriptor = os.open(self.owner, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return ("safe_absent" if directory is None else "disputed"), None, None
        with os.fdopen(descriptor, "rb") as handle:
            owner = os.fstat(handle.fileno())
            if not _private_file(owner, 512):
                return "disputed", None, None
            payload = handle.read(513)
        try:
            record = json.loads(payload)
        except (ValueError, RecursionError):
            return "disputed", None, None
        if (not isinstance(record, dict) or set(record) != {"namespace", "device", "inode"}
                or record["namespace"] != self.namespace or type(record["device"]) is not int
                or type(record["inode"]) is not int or record["device"] < 0 or record["inode"] <= 0
                or json.dumps(record, sort_keys=True).encode("ascii") != payload):
            return "disputed", None, None
        if directory is not None and (
            not _private_directory_info(directory)
            or (record["device"], record["inode"]) != (directory.st_dev, directory.st_ino)
            or (empty and next(self.path.iterdir(), None) is not None)
        ):
            return "disputed", None, None
        return "owned", directory, owner

    def observe(self):
        try:
            return self._identity(empty=True)[0]
        except OSError:
            return "disputed"

    def remove(self):
        state, directory, owner = self._identity(empty=True)
        if state != "owned" or not os.path.samestat(owner, self.owner.lstat()):
            raise OSError("cross key-store intent ownership is unproved")
        if directory is not None:
            if not os.path.samestat(directory, self.path.lstat()):
                raise OSError("cross key-store intent directory changed")
            self.path.rmdir()
            _sync_directory(self.path.parent)
        if not os.path.samestat(owner, self.owner.lstat()):
            raise OSError("cross key-store intent owner changed")
        self.owner.unlink()
        _sync_directory(self.path.parent)


class _PlatformStore:
    """Replacement that cannot take effect unobserved after its caller dies.

    Neither helper CLI can cancel or version-fence a request whose caller has
    died, so the adapter orders the write instead:

    1. Before dispatch it durably records an intent naming the slot and keyed
       digests, never the values, of the expected and successor bytes.
    2. It holds an exclusive lock on that intent and hands the same open file
       description to the helper. The caller's death cannot release the lock
       while the helper lives. The helper runs in its own session, so a
       terminal hangup cannot end it mid-request.
    3. Every reader first recovers an intent. A held lock is an outstanding
       writer and is reported as OUTSTANDING, never as a value. A free lock
       means the helper has exited: a matching successor digest settles
       forward, a matching expected digest settles back, and anything else
       leaves the intent and the slot unknown.

    A helper this adapter had to kill is the one case where its request may
    still be queued in the backend, so that intent can only settle forward.
    """

    timeout = 10

    def __init__(self, root, helper):
        self.helper = helper
        self.intent_directory = IntentDirectory(root.tenant_home)
        self.namespace = self.intent_directory.namespace
        self.intents = self.intent_directory.path
        self.environment = {"HOME": str(Path.home()), "LC_ALL": "C", "PATH": "/usr/bin:/bin"}

    def qualified(self):
        # R8.2 requires ordering through backend completion after caller death.
        # Neither CLI exposes a qualified operation/version fence on this build.
        raise _unavailable()

    def _run(self, args, payload=b"", pass_fds=()):
        try:
            return subprocess.run(
                (str(self.helper), *args), input=payload, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=self.environment, check=False, timeout=self.timeout,
                pass_fds=pass_fds, start_new_session=bool(pass_fds),
            )
        except subprocess.TimeoutExpired:
            # subprocess.run killed the helper; whether its request had already
            # been sent is not observable.
            return _KILLED
        except OSError:
            return None

    def observe(self, slot):
        _verify_slot(slot)
        return self._recovered(slot)

    def repair_intent(self, slot):
        """Settle an exact intent only when its surviving evidence proves the outcome."""
        _verify_slot(slot)
        return self._recovered(slot, repair=True)

    def replace(self, slot, expected, successor):
        _verify_slot(slot)
        for value in (expected, successor):
            if value is not None and not isinstance(value, bytes):
                raise ValueError("invalid cross store value")
        if successor is not None and not successor:
            raise ValueError("invalid cross store value")
        try:
            if not self.intent_directory.ensure():
                return WriteOutcome.UNKNOWN
            # A dead writer's intent is settled before a new request exists.
            current = self._recovered(slot)
            if current.outcome is ReadOutcome.OUTSTANDING:
                return WriteOutcome.OUTSTANDING
            if current.outcome is ReadOutcome.PRESENT:
                if current.value != expected:
                    return WriteOutcome.UNAPPLIED
            elif current.outcome is ReadOutcome.CONFIRMED_ABSENT:
                if expected is not None:
                    return WriteOutcome.UNAPPLIED
            else:
                return WriteOutcome.UNKNOWN
            return self._issue_recorded(slot, expected, successor)
        except OSError:
            return WriteOutcome.UNKNOWN

    def _issue_recorded(self, slot, expected, successor):
        path = self._intent_path(slot)
        nonce = os.urandom(16).hex()
        record = {
            "version": 1, "slot": slot, "nonce": nonce, "state": "issuing",
            "expected": _digest(nonce, expected), "successor": _digest(nonce, successor),
        }
        # The intent becomes visible only complete and already locked, so no
        # reader can take an empty file or the lock before its writer does.
        staging = self.intents / f".{nonce}.staging"
        descriptor = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._write_record(descriptor, record)
            try:
                os.link(staging, path)
            finally:
                os.unlink(staging)
            _sync_directory(self.intents)
            if self._issue(slot, successor, lock=descriptor) is _KILLED:
                record["state"] = "killed"
                self._write_record(descriptor, record)
                return WriteOutcome.UNKNOWN
            settled = self._settle(path, descriptor, record, self._lookup(slot))
            return WriteOutcome.UNKNOWN if settled is None else settled
        finally:
            os.close(descriptor)

    def _recovered(self, slot, *, repair=False):
        """Settle a dead writer's intent, then read the slot."""
        path = self._intent_path(slot)
        try:
            if not _private_directory_info(self.intents.lstat()):
                return Observation(ReadOutcome.UNKNOWN)
            if os.path.lexists(self.intent_directory.owner) and self.intent_directory._identity()[0] != "owned":
                return Observation(ReadOutcome.UNKNOWN)
            descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            return self._lookup(slot)
        except OSError:
            return Observation(ReadOutcome.UNKNOWN)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return Observation(ReadOutcome.OUTSTANDING)
            record = self._read_record(descriptor, slot)
            if record is None or (record["state"] == "killed" and not repair):
                return Observation(ReadOutcome.UNKNOWN)
            observed = self._lookup(slot)
            if self._settle(path, descriptor, record, observed) is None:
                return Observation(ReadOutcome.UNKNOWN)
            return self._lookup(slot)
        except OSError:
            return Observation(ReadOutcome.UNKNOWN)
        finally:
            os.close(descriptor)

    def _settle(self, path, descriptor, record, observed):
        """Remove the intent only when a conclusive readback matches a digest."""
        if observed.outcome is ReadOutcome.PRESENT:
            digest = _digest(record["nonce"], observed.value)
        elif observed.outcome is ReadOutcome.CONFIRMED_ABSENT:
            digest = _digest(record["nonce"], None)
        else:
            return None
        if digest == record["successor"]:
            result = WriteOutcome.APPLIED
        elif digest == record["expected"] and record["state"] == "issuing":
            result = WriteOutcome.UNAPPLIED
        else:
            return None
        if not os.path.samestat(os.fstat(descriptor), path.lstat()):
            return None
        os.unlink(path)
        _sync_directory(self.intents)
        return result

    def _intent_path(self, slot):
        return self.intents / (sha256(slot.encode("ascii")).hexdigest()[:32] + ".intent")

    @staticmethod
    def _write_record(descriptor, record):
        os.ftruncate(descriptor, 0)
        os.pwrite(descriptor, json.dumps(record, sort_keys=True).encode("ascii"), 0)
        os.fsync(descriptor)

    @staticmethod
    def _read_record(descriptor, slot):
        info = os.fstat(descriptor)
        if not _private_file(info, 4096):
            return None
        try:
            payload = os.pread(descriptor, 4097, 0)
            record = json.loads(payload)
        except (ValueError, RecursionError):
            return None
        valid = (
            len(payload) == info.st_size and isinstance(record, dict)
            and set(record) == {"version", "slot", "state", "nonce", "expected", "successor"}
            and type(record["version"]) is int and record["version"] == 1 and record["slot"] == slot
            and record["state"] in ("issuing", "killed")
            and isinstance(record["nonce"], str) and re.fullmatch("[0-9a-f]{32}", record["nonce"])
            and all(isinstance(record[name], str) and re.fullmatch("absent|[0-9a-f]{32}", record[name])
                    for name in ("expected", "successor"))
            and json.dumps(record, sort_keys=True).encode("ascii") == payload
        )
        return record if valid else None


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _digest(nonce, value):
    if value is None:
        return _ABSENT
    return sha256(b"floati-cross-keystore-intent\0" + nonce.encode("ascii") + b"\0" + value).hexdigest()[:32]


def _private_directory_info(metadata):
    return stat.S_ISDIR(metadata.st_mode) and metadata.st_uid == os.getuid() and not metadata.st_mode & 0o077


def _private_file(info, limit):
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1 and 0 < info.st_size <= limit)


class KeychainStore(_PlatformStore):
    """Login keychain helper with a fixed service and explicit keychain path."""

    @classmethod
    def probe(cls, root):
        helper = Path("/usr/bin/security")
        keychain = Path.home() / "Library/Keychains/login.keychain-db"
        if sys.platform != "darwin" or not _trusted_helper(helper):
            raise _unavailable()
        try:
            metadata = keychain.lstat()
        except OSError:
            raise _unavailable() from None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise _unavailable()
        return cls(root, helper, keychain)

    def __init__(self, root, helper, keychain):
        super().__init__(root, helper)
        self.keychain = str(keychain)

    def _selector(self, slot):
        return "-s", _SERVICE, "-a", f"{self.namespace}/{slot}"

    def _lookup(self, slot):
        result = self._run(("find-generic-password", "-w", *self._selector(slot), self.keychain))
        if result is None or result is _KILLED:
            return Observation(ReadOutcome.UNREACHABLE)
        if result.returncode == 0:
            return _decode(result.stdout)
        # Measured on macOS: errSecItemNotFound exits 44 and nothing else does.
        if result.returncode == 44:
            return Observation(ReadOutcome.CONFIRMED_ABSENT)
        return Observation(ReadOutcome.UNKNOWN)

    def _issue(self, slot, successor, lock=None):
        selector = self._selector(slot)
        fds = () if lock is None else (lock,)
        if successor is None:
            return self._run(("delete-generic-password", *selector, self.keychain), pass_fds=fds)
        # security -i interprets stdin as commands. All variable words other
        # than the quoted path are drawn from fixed safe alphabets.
        path = '"' + self.keychain.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if "\n" in path or "\r" in path:
            return None
        words = ("add-generic-password", "-U", *selector, "-w", _wire(successor), path)
        return self._run(("-i",), (" ".join(words) + "\n").encode(), pass_fds=fds)


class SecretServiceStore(_PlatformStore):
    """Root-scoped Secret Service helper on the local user session bus."""

    @classmethod
    def probe(cls, root):
        helper = Path("/usr/bin/secret-tool")
        if sys.platform != "linux" or not _trusted_helper(helper):
            raise _unavailable()
        bus = Path("/run/user") / str(os.getuid()) / "bus"
        try:
            identity = bus.lstat()
        except OSError:
            raise _unavailable() from None
        if not stat.S_ISSOCK(identity.st_mode) or identity.st_uid != os.getuid():
            raise _unavailable()
        adapter = cls(root, helper)
        adapter.environment["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
        return adapter

    def _selector(self, slot):
        return "service", _SERVICE, "tenant", self.namespace, "slot", slot

    def _lookup(self, slot):
        result = self._run(("lookup", *self._selector(slot)))
        if result is None or result is _KILLED:
            return Observation(ReadOutcome.UNREACHABLE)
        if result.returncode == 0:
            return _decode(result.stdout)
        # Measured on libsecret 0.21: no match exits 1 with empty output. Every
        # service error prints a message, so silence is the only absence.
        if result.returncode == 1 and not result.stdout and not result.stderr:
            return Observation(ReadOutcome.CONFIRMED_ABSENT)
        return Observation(ReadOutcome.UNKNOWN)

    def _issue(self, slot, successor, lock=None):
        selector = self._selector(slot)
        fds = () if lock is None else (lock,)
        if successor is None:
            return self._run(("clear", *selector), pass_fds=fds)
        return self._run(("store", f"--label={_SERVICE}", *selector), _wire(successor).encode(), pass_fds=fds)
