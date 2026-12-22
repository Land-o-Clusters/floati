"""Independent cross-store observations and ordered replacement.

The fixture can model a helper whose result is unresolved across invocations.
Platform helpers use private pipes. R8.2 qualification is required before
either installed helper can be used to issue a production replacement.
"""
from __future__ import annotations

from base64 import b64decode, b64encode
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, fields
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
from threading import Lock, RLock, local
from typing import Protocol

from .cross_anchor import (Anchor, EnableCreate, Handoff, Narrowing, NarrowingHandoff, OutstandingWrite,
                           QuotaMigration, QuotaMigrationPending)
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
    """The journal's anchor or quota slot. A byte store carries values through the closed codec."""

    def __init__(self, store: KeyStore, slot: str, *, codec: bool = False):
        self.store = store
        self.slot = slot
        self.codec = codec

    def read(self):
        current = self.store.observe(self.slot)
        if current.outcome is ReadOutcome.PRESENT:
            if not self.codec:
                return current.value
            try:
                return decode_store_value(current.value)
            except ValueError:
                raise OSError("independent store value is not a journal value") from None
        if current.outcome is ReadOutcome.CONFIRMED_ABSENT:
            return None
        if current.outcome is ReadOutcome.OUTSTANDING:
            return OutstandingWrite()
        raise OSError("independent store evidence is unavailable")

    def compare_and_set(self, expected, successor):
        if self.codec:
            expected, successor = (None if value is None else encode_store_value(value)
                                   for value in (expected, successor))
        return self.store.replace(self.slot, expected, successor) is WriteOutcome.APPLIED


_CODEC_TYPES = {kind.__name__: kind for kind in (
    Anchor, EnableCreate, Handoff, Narrowing, NarrowingHandoff, QuotaMigration, QuotaMigrationPending)}
_CODEC_LIMIT = 64 * 1024


def _encode_part(value):
    if value is None or isinstance(value, str) or type(value) is int:
        return value
    if type(value) is tuple:
        return {"tuple": [_encode_part(item) for item in value]}
    if type(value) is bytes:
        return {"bytes": value.hex()}
    if _CODEC_TYPES.get(type(value).__name__) is type(value):
        body = {item.name: _encode_part(getattr(value, item.name)) for item in fields(value)}
        return dict(body, **{"$": type(value).__name__})
    raise ValueError("unsupported cross store value")


def _decode_part(value):
    if value is None or isinstance(value, str) or type(value) is int:
        return value
    if isinstance(value, dict):
        if set(value) == {"tuple"} and isinstance(value["tuple"], list):
            return tuple(_decode_part(item) for item in value["tuple"])
        if set(value) == {"bytes"} and isinstance(value["bytes"], str) and re.fullmatch(
                "(?:[0-9a-f]{2})*", value["bytes"]):
            return bytes.fromhex(value["bytes"])
        kind = _CODEC_TYPES.get(value.get("$"))
        if kind is not None:
            names = {item.name for item in fields(kind)}
            if set(value) == names | {"$"}:
                return kind(**{name: _decode_part(value[name]) for name in names})
    raise ValueError("invalid cross store value")


def encode_store_value(value) -> bytes:
    """The one canonical byte form of a journal store value."""
    if _CODEC_TYPES.get(type(value).__name__) is not type(value):
        raise ValueError("unsupported cross store value")
    payload = json.dumps(_encode_part(value), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    if len(payload) > _CODEC_LIMIT:
        raise ValueError("cross store value is too large")
    return payload


def decode_store_value(payload):
    """Decode only the canonical form of a closed journal value; anything else is a ValueError."""
    if type(payload) is not bytes or not 0 < len(payload) <= _CODEC_LIMIT:
        raise ValueError("invalid cross store value")
    try:
        body = json.loads(payload)
        value = _decode_part(body) if isinstance(body, dict) and "$" in body else None
    except RecursionError:
        raise ValueError("invalid cross store value") from None
    if value is None or encode_store_value(value) != payload:
        raise ValueError("invalid cross store value")
    return value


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


def _unavailable(admission=None):
    """One refusal code; `admission` names the failed condition for diagnostics, never for display."""
    refusal = ProtocolRefusal("cross_key_store_unavailable",
                              "The cross-machine key store is unavailable or unqualified.")
    refusal.admission = admission
    return refusal


def _contract_ruling():
    # The production gate. It stays closed until the architect's R8.2 contract
    # ruling removes this refusal; no flag, setting or environment opens it.
    raise _unavailable("contract_ruling_pending")


_ABSENT = "absent"
_KILLED = object()
_DISPUTED = object()
_TAG = 16  # Bytes of the non-reusable operation tag in front of every stored value.
_STATE = re.compile(r"absent|[0-9a-f]{32}\Z")


def _slot_file(slot, suffix):
    return sha256(slot.encode("ascii")).hexdigest()[:32] + suffix


def _fence_state(descriptor, name):
    """(slot, state) of a valid fence record named `name`, else None."""
    info = os.fstat(descriptor)
    if not _private_file(info, 512):
        return None
    payload = os.pread(descriptor, 513, 0)
    try:
        record = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(record, dict) or set(record) != {"version", "slot", "state"}
            or type(record["version"]) is not int or record["version"] != 1
            or not isinstance(record["slot"], str) or not _SLOT.fullmatch(record["slot"])
            or _slot_file(record["slot"], ".fence") != name
            or not isinstance(record["state"], str) or not _STATE.fullmatch(record["state"])
            or json.dumps(record, sort_keys=True).encode("ascii") != payload):
        return None
    return record["slot"], record["state"]


def _fence_file(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        return _fence_state(descriptor, path.name)
    finally:
        os.close(descriptor)


class IntentDirectory:
    """One root's private intent directory and its creation evidence.

    Besides live intents it holds one fence record per slot the adapter has
    settled. A record whose state is absent guards nothing teardown keeps, so
    retirement removes it with the directory; any other entry keeps it.
    """

    def __init__(self, tenant_home):
        self.home = tenant_home
        self.path = tenant_home / "cross-keystore"
        self.owner = tenant_home / "cross-keystore.owner"
        self.namespace = sha256(os.fsencode(tenant_home)).hexdigest()

    def _retirable(self):
        """Names of settled-absent fence records, or None if anything else is present."""
        names = []
        with os.scandir(self.path) as entries:
            for entry in entries:
                state = _fence_file(self.path / entry.name)
                if not state or state[1] != _ABSENT:
                    return None
                names.append(entry.name)
        return names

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
            or (empty and self._retirable() is None)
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
            retired = self._retirable()
            if retired is None:
                raise OSError("cross key-store intent directory holds unsettled entries")
            for name in retired:
                os.unlink(self.path / name)
            if retired:
                _sync_directory(self.path)
            self.path.rmdir()
            _sync_directory(self.path.parent)
        if not os.path.samestat(owner, self.owner.lstat()):
            raise OSError("cross key-store intent owner changed")
        self.owner.unlink()
        _sync_directory(self.path.parent)


class _MaintenanceGrant:
    """Proof that this store holds the maintenance exclusion right now."""


class _PlatformStore:
    """Replacement whose late effects are always observed, after any caller or helper death.

    Neither helper CLI can cancel or version-fence a request whose sender has
    died, and neither offers a barrier for work a daemon has already queued.
    So the adapter fences what it writes (R8.2, conditional replacement fence):

    1. Every stored value is a fresh 16-byte operation tag followed by the
       value. A tag is never reused, so a physical value names its operation.
    2. A per-slot fence record names the slot's settled state: the tag of the
       last operation settled forward, or absent. A reader accepts a physical
       state only when it equals that record. Without a record, absence is
       absent and any present value is UNKNOWN.
    3. Before dispatch, an intent records the slot, the expected state and the
       successor state, never a value. It is locked and the same open file
       description goes to the helper, so a live helper reads as OUTSTANDING.
    4. A free intent settles forward only on the successor's tag, and back
       only on the fence record's own state. Either way the record is updated
       before the intent goes. A helper the adapter had to kill settles only
       under the maintenance exclusion.

    A request that lands after its intent settled back therefore shows up as a
    state the fence record does not name: UNKNOWN, never a value or absence.
    The provenance marker is the one write outside the fence. It is a fixed,
    write-once value that the adapter never removes, so landing late can only
    make an established root read as established.
    """

    timeout = 10
    # No qualified mode in which the protected issue cannot prompt (SURFACE-20).
    noninteractive = None

    def __init__(self, root, helper):
        self.helper = helper
        self.intent_directory = IntentDirectory(root.tenant_home)
        self.namespace = self.intent_directory.namespace
        self.intents = self.intent_directory.path
        self.environment = {"HOME": str(Path.home()), "LC_ALL": "C", "PATH": "/usr/bin:/bin"}
        self.anchor = _JournalSlot(self, "anchor", codec=True)
        self.quota = _JournalSlot(self, "quota-migration", codec=True)
        self._held = local()
        self._grant = None

    # -- admission ------------------------------------------------------------

    def admit(self, *, maintenance=False):
        """Refuse unless the helper, the root's provenance and its intents are qualified."""
        if not _trusted_helper(self.helper):
            raise _unavailable("helper_unqualified")
        try:
            owned = self.intent_directory._identity()[0]
            names = [entry.name for entry in os.scandir(self.intents)] if (
                owned == "owned" and self.intents.is_dir()) else []
            fences = [_fence_file(self.intents / name) for name in names if name.endswith(".fence")]
        except OSError:
            owned, names, fences = "disputed", [], []
        # A foreign owner record or a fence record the adapter did not write
        # cannot be repaired, so maintenance refuses them too.
        if owned == "disputed" or not all(fences):
            raise _unavailable("provenance_disputed")
        # An open, killed, corrupt or unexplained entry: only maintenance proceeds.
        if not maintenance and any(not name.endswith(".fence") for name in names):
            raise _unavailable("intent_unsettled")
        if self.noninteractive is None:
            raise _unavailable("noninteractive_unqualified")

    def qualified(self, *, maintenance=False):
        self.admit(maintenance=maintenance)
        _contract_ruling()
        return self

    # -- exclusion, maintenance and provenance -----------------------------

    @contextmanager
    def _exclusion(self, *, blocking):
        depth = getattr(self._held, "depth", 0)
        if depth:
            self._held.depth = depth + 1
            try:
                yield
            finally:
                self._held.depth = depth
            return
        # The lock is on the root's own directory, which every validated root
        # already has, so taking it creates nothing: readers stay side-effect free.
        home = self.intent_directory.home
        descriptor = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            if (not os.path.samestat(os.fstat(descriptor), home.lstat())
                    or self.intent_directory._identity()[0] not in ("owned", "safe_absent")):
                raise OSError("cross key-store root or intent directory changed")
            self._held.depth = 1
            try:
                yield
            finally:
                self._held.depth = 0
        finally:
            os.close(descriptor)

    def exclude(self, root):
        """The root's stable exclusion, outside the journal restore set. It never writes."""
        if root.tenant_home != self.intent_directory.home:
            raise OSError("cross key-store exclusion names another root")
        return self._exclusion(blocking=True)

    @contextmanager
    def maintenance(self):
        """The authorized maintenance exclusion. Only its live grant can repair an intent."""
        stack = ExitStack()
        try:
            stack.enter_context(self._exclusion(blocking=False))
        except BlockingIOError:
            stack.close()
            raise _unavailable("maintenance_exclusion_held") from None
        except OSError:
            stack.close()
            raise _unavailable("provenance_disputed") from None
        with stack:
            self._grant = _MaintenanceGrant()
            try:
                yield self._grant
            finally:
                self._grant = None

    def intent_slots(self):
        """Slots with a readable intent. An unreadable one stays where it is."""
        slots = []
        try:
            entries = sorted(os.scandir(self.intents), key=lambda entry: entry.name)
        except FileNotFoundError:
            return slots
        for entry in entries:
            if not entry.name.endswith(".intent"):
                continue
            try:
                record = json.loads((self.intents / entry.name).read_bytes()[:4097])
            except (OSError, ValueError, RecursionError):
                continue
            slot = record.get("slot") if isinstance(record, dict) else None
            if isinstance(slot, str) and _SLOT.fullmatch(slot) and _slot_file(slot, ".intent") == entry.name:
                slots.append(slot)
        return slots

    def _marker(self):
        return b"floati-cross-provenance-v1:" + self.namespace.encode("ascii")

    def read(self, root):
        if root.tenant_home != self.intent_directory.home:
            return None
        current = self._lookup("provenance")
        if current.outcome is ReadOutcome.PRESENT and current.value == self._marker():
            return "established"
        if current.outcome is ReadOutcome.CONFIRMED_ABSENT:
            return "never_established"
        return None

    def mark_established(self, root):
        state = self.read(root)
        if state == "never_established":
            result = self._issue("provenance", self._marker())
            if result is None or result is _KILLED or result.returncode != 0:
                return False
            state = self.read(root)
        return state == "established"

    def prove_unbound(self):
        """No journal slot was ever settled present and no intent is open."""
        if any(self.observe(slot).outcome is not ReadOutcome.CONFIRMED_ABSENT
               for slot in ("anchor", "sentinel", "quota-migration")):
            return False
        try:
            return not self.intents.exists() or self.intent_directory._retirable() is not None
        except OSError:
            return False

    # -- reads and writes ---------------------------------------------------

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
        """A read never settles: a dead writer's intent reads UNKNOWN and stays for the maintenance pass."""
        _verify_slot(slot)
        return self._recovered(slot, settle=False)

    def repair_intent(self, slot, grant=None):
        """Settle an exact intent only under this store's live maintenance grant."""
        if grant is None or grant is not self._grant:
            raise _unavailable("maintenance_exclusion_required")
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
            fence = self._fence(slot)
            if fence is _DISPUTED:
                return WriteOutcome.UNKNOWN
            return self._issue_recorded(slot, _ABSENT if fence is None else fence, successor)
        except OSError:
            return WriteOutcome.UNKNOWN

    @staticmethod
    def _unlink_staging(staging, descriptor):
        # Only the writer can attribute this temporary name to its open file.
        # Never sweep unrecognized entries during repair or disable.
        if not os.path.samestat(os.fstat(descriptor), staging.lstat()):
            raise OSError("cross key-store staging file changed")
        os.unlink(staging)
        _sync_directory(staging.parent)

    def _issue_recorded(self, slot, expected, successor):
        path = self._intent_path(slot)
        tag = os.urandom(_TAG)
        nonce = tag.hex()
        record = {
            "version": 2, "slot": slot, "nonce": nonce, "state": "issuing",
            "expected": expected, "successor": _ABSENT if successor is None else nonce,
        }
        # The intent becomes visible only complete and already locked, so no
        # reader can take an empty file or the lock before its writer does.
        staging = self.intents / f".{nonce}.staging"
        descriptor = os.open(staging, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._write_record(descriptor, record)
                os.link(staging, path)
            finally:
                self._unlink_staging(staging, descriptor)
            # Owning the intent orders writers; a settlement in between moved the fence.
            if (self._fence(slot) or _ABSENT) != expected:
                os.unlink(path)
                _sync_directory(self.intents)
                return WriteOutcome.UNAPPLIED
            payload = None if successor is None else tag + successor
            if self._issue(slot, payload, lock=descriptor) is _KILLED:
                record["state"] = "killed"
                self._write_record(descriptor, record)
                return WriteOutcome.UNKNOWN
            settled = self._settle(path, descriptor, record, self._physical(slot))
            return WriteOutcome.UNKNOWN if settled is None else settled
        finally:
            os.close(descriptor)

    def _physical(self, slot):
        """(state, value, observation): state is absent, the writing operation's tag, or None."""
        observed = self._lookup(slot)
        if observed.outcome is ReadOutcome.CONFIRMED_ABSENT:
            return _ABSENT, None, observed
        if observed.outcome is ReadOutcome.PRESENT and len(observed.value) > _TAG:
            return observed.value[:_TAG].hex(), observed.value[_TAG:], observed
        return None, None, observed

    def _settled(self, slot):
        """Read a slot with no open intent, accepting only the state its fence names."""
        fence = self._fence(slot)
        state, value, observed = self._physical(slot)
        if state is None:
            if observed.outcome is ReadOutcome.PRESENT:
                return Observation(ReadOutcome.UNKNOWN)
            return observed
        if fence is _DISPUTED or state != (fence or _ABSENT):
            return Observation(ReadOutcome.UNKNOWN)
        if state == _ABSENT:
            return Observation(ReadOutcome.CONFIRMED_ABSENT)
        return Observation(ReadOutcome.PRESENT, value)

    def _recovered(self, slot, *, repair=False, settle=True):
        """Settle a dead writer's intent, then read the slot through its fence.

        With `settle=False` (every plain read) an intent is reported, never settled.
        """
        path = self._intent_path(slot)
        try:
            if not _private_directory_info(self.intents.lstat()):
                return Observation(ReadOutcome.UNKNOWN)
            if os.path.lexists(self.intent_directory.owner) and self.intent_directory._identity()[0] != "owned":
                return Observation(ReadOutcome.UNKNOWN)
            descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except FileNotFoundError:
            return self._settled(slot)
        except OSError:
            return Observation(ReadOutcome.UNKNOWN)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return Observation(ReadOutcome.OUTSTANDING)
            record = self._read_record(descriptor, slot)
            if record is None or not settle or (record["state"] == "killed" and not repair):
                return Observation(ReadOutcome.UNKNOWN)
            if self._settle(path, descriptor, record, self._physical(slot), repair=repair) is None:
                return Observation(ReadOutcome.UNKNOWN)
            return self._settled(slot)
        except OSError:
            return Observation(ReadOutcome.UNKNOWN)
        finally:
            os.close(descriptor)

    def _settle(self, path, descriptor, record, observed, *, repair=False):
        """Move the fence and remove the intent only when the physical state proves the outcome.

        Forward needs the successor's own tag. Back needs the fence record's
        own state; a later landing of this operation is then a state no fence
        record names. A killed helper's intent settles back only in repair.
        """
        state = observed[0]
        fence = self._fence(record["slot"])
        if state is None or fence is _DISPUTED:
            return None
        if state == record["successor"]:
            result = WriteOutcome.APPLIED
        elif (state == record["expected"] == (fence or _ABSENT)
              and (record["state"] == "issuing" or repair)):
            result = WriteOutcome.UNAPPLIED
        else:
            return None
        if not os.path.samestat(os.fstat(descriptor), path.lstat()):
            return None
        self._write_fence(record["slot"], state)
        os.unlink(path)
        _sync_directory(self.intents)
        return result

    def _intent_path(self, slot):
        return self.intents / _slot_file(slot, ".intent")

    def _fence(self, slot):
        """The slot's fenced state, None with no record, or _DISPUTED."""
        state = _fence_file(self.intents / _slot_file(slot, ".fence"))
        if state is False:
            return None
        if state is None or state[0] != slot:
            return _DISPUTED
        return state[1]

    def _write_fence(self, slot, state):
        payload = json.dumps({"version": 1, "slot": slot, "state": state}, sort_keys=True).encode("ascii")
        staging = self.intents / f".{os.urandom(16).hex()}.fence-staging"
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            if os.write(descriptor, payload) != len(payload):
                raise OSError("short cross key-store fence write")
            os.fsync(descriptor)
            os.replace(staging, self.intents / _slot_file(slot, ".fence"))
        except (OSError, KeyboardInterrupt):
            # Keep the published intent for maintenance, even if the write landed.
            self._unlink_staging(staging, descriptor)
            raise
        finally:
            os.close(descriptor)
        _sync_directory(self.intents)

    @staticmethod
    def _write_record(descriptor, record):
        payload = json.dumps(record, sort_keys=True).encode("ascii")
        os.ftruncate(descriptor, 0)
        written = os.pwrite(descriptor, payload, 0)
        # The killed marker updates an already published intent under its lock.
        # Finish only that record in place. A short initial write must abort dispatch.
        while record["state"] == "killed" and 0 < written < len(payload):
            count = os.pwrite(descriptor, payload[written:], written)
            if count <= 0:
                break
            written += count
        os.fsync(descriptor)
        if written != len(payload):
            raise OSError("short cross key-store intent write")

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
            and type(record["version"]) is int and record["version"] == 2 and record["slot"] == slot
            and record["state"] in ("issuing", "killed")
            and isinstance(record["nonce"], str) and re.fullmatch("[0-9a-f]{32}", record["nonce"])
            and all(isinstance(record[name], str) and _STATE.fullmatch(record[name])
                    for name in ("expected", "successor"))
            and record["successor"] in (_ABSENT, record["nonce"]) and record["expected"] != record["nonce"]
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
