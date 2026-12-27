"""Independent cross-store observations and ordered replacement.

The fixture can model a helper whose result is unresolved across invocations.
Platform helpers use private pipes. `_PlatformStore.qualified` admits a store
only with a mode of its own in which no window can open; see `noninteractive`.
"""
from __future__ import annotations

import atexit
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
import select
import shlex
import stat
import subprocess
import sys
from threading import Lock, RLock, local
from time import monotonic, sleep
from typing import Protocol

from . import cross_secret_service as client  # Its exit codes only.
from .cross_anchor import (Anchor, EnableCreate, Handoff, Narrowing, NarrowingHandoff, OutstandingWrite,
                           QuotaMigration, QuotaMigrationPending)
from .copy import register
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

    def kept_slots(self):
        with self._lock:
            return sorted(self._items)

    def settle_leftovers(self):
        return {}  # This store has no files of its own.

    def foreign_entries(self):
        return []

    def interrupt_next(self, outcome):
        with self._lock:
            self._next = outcome

    def exclude(self, root):
        return self._provenance_lock

    def read(self, root):
        """Fixture provenance lives outside the restored journal image."""
        with self._provenance_lock, self._lock:
            return "established" if self._journal_established else "never_established"

    def mark_established(self, root):
        with self._provenance_lock:
            self._journal_established = True
            return True

    def prove_unbound(self):
        """Empty now, as the platform adapter answers. Only the marker says whether it was ever used."""
        with self._lock:
            return self._pending is None and not self._items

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


_DRAFT = "cross disable result; DRAFT-OPUS 2026-12-22"
_KEPT = register("cross.disable.kept", "One marker stays in your key store. It is not a key.", _DRAFT)
_KEPT_WHY = register("cross.disable.kept.why", "It shows this folder used cross-machine, "
                     "so a restored copy cannot pass as new. Remove it only if you will never turn cross-machine on "
                     "again in this folder.", "cross disable result; DRAFT-OPUS 2026-12-23")


def kept_marker(root, kind):
    """What a complete disable leaves in the key store on purpose, and the command that removes it by hand."""
    namespace = IntentDirectory(root.tenant_home).namespace
    remove = (["security", "delete-generic-password", "-s", _SERVICE, "-a", namespace + "/provenance"]
              if kind == "keychain" else
              ["secret-tool", "clear", "service", _SERVICE, "tenant", namespace, "slot", "provenance"])
    return {"item": "provenance", "copy": _KEPT, "why": _KEPT_WHY, "remove": remove}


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


UNFINISHED_CHANGE = register(
    "cross.store.unfinished", "A change to the key store is not finished. Run the same command again.",
    "cross-machine refusal while a key store write is open; OPUS-RULED 2026-12-24")
UNFINISHED_CHANGE_NEXT = register(
    "cross.store.unfinished.remedy", "If this stays, run:\n{command}",
    "cross-machine refusal while a key store write is open; OPUS-RULED 2026-12-24")


def _unfinished_change(home):
    """A change that somebody else is writing right now, or that ended in the middle. Only the second one stays."""
    refusal = ProtocolRefusal(
        "cross_key_store_unavailable", UNFINISHED_CHANGE,
        UNFINISHED_CHANGE_NEXT.format(command=f"floati cross status --root {shlex.quote(str(home))} --repair"))
    refusal.admission = "intent_unsettled"
    return refusal


_ABSENT = "absent"
_KILLED = object()
_DISPUTED = object()
STORE_FOLDER = "cross-keystore"  # Under the tenant home. A machine's sends take turns on it (R12 Am5.7).
_TAG = 16  # Bytes of the non-reusable operation tag in front of every stored value.
_STATE = re.compile(r"absent|[0-9a-f]{32}\Z")
_PUBLISHED = re.compile(r"[0-9a-f]{32}\.(?:fence|intent)\Z")
_STAGING = re.compile(r"\.([0-9a-f]{32})\.(staging|fence-staging)\Z")
_WRITER_WAIT = 5  # Seconds a writer waits for a clean-up, which holds the files only for a few unlinks.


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


def _staging_begins(payload, nonce):
    """Whether `payload` begins a canonical intent record of `nonce`, or a fence record when `nonce` is None."""
    any_hex = "?" * 32  # JSON of these records never holds this character.
    states = (_ABSENT, any_hex)
    for slot in ("anchor", "sentinel", "quota-migration", "pair/" + any_hex):
        for record in [{"version": 1, "slot": slot, "state": state} for state in states] if nonce is None else [
                {"version": 2, "slot": slot, "nonce": nonce, "state": "issuing", "expected": expected,
                 "successor": successor} for expected in states for successor in (_ABSENT, nonce)]:
            whole = json.dumps(record, sort_keys=True).encode("ascii")
            if len(payload) <= len(whole) and all(
                    found == wanted or (wanted == 0x3F and found in b"0123456789abcdef")
                    for found, wanted in zip(payload, whole)):
                return True
    return False


class IntentDirectory:
    """One root's private intent directory and its creation evidence.

    Besides live intents it holds one fence record per slot the adapter has
    settled. A record whose state is absent guards nothing teardown keeps, so
    retirement removes it with the directory; any other entry keeps it.
    """

    def __init__(self, tenant_home):
        self.home = tenant_home
        self.path = tenant_home / STORE_FOLDER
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
        self.finish_creation()
        state, directory, _ = self._identity()
        return state == "owned" and directory is not None

    def _record(self, directory):
        return json.dumps({"namespace": self.namespace, "device": directory.st_dev, "inode": directory.st_ino},
                          sort_keys=True).encode("ascii")

    def finish_creation(self):
        """Write the owner record of a folder just made, or the rest of it after a kill. Every byte is known here."""
        if self._identity()[0] != "unfinished":
            return
        # Not exclusive: another writer that finishes the same folder writes the same bytes.
        descriptor = os.open(self.owner, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(self._record(self.path.lstat()))
            handle.flush()
            os.fsync(handle.fileno())
        _sync_directory(self.path.parent)

    def _created_in_part(self, directory, payload, info=None):
        """An empty private folder with no owner record, or with only the start of the exact record that names it."""
        return (directory is not None and _private_directory_info(directory) and not os.listdir(self.path)
                and len(payload) < len(self._record(directory)) and self._record(directory).startswith(payload)
                and (info is None or (stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                                      and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)))

    def _identity(self, *, empty=False):
        try:
            directory = self.path.lstat()
        except FileNotFoundError:
            directory = None
        try:
            descriptor = os.open(self.owner, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return ("safe_absent" if directory is None else
                    "unfinished" if self._created_in_part(directory, b"") else "disputed"), None, None
        with os.fdopen(descriptor, "rb") as handle:
            owner = os.fstat(handle.fileno())
            payload = handle.read(513)
            if self._created_in_part(directory, payload, owner):
                return "unfinished", None, None
            if not _private_file(owner, 512):
                return "disputed", None, None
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

    @contextmanager
    def hold(self, kind, wait=0.0):
        """Hold the adapter's files: writers share them, and clean-up or retirement needs them alone.

        The lock is on the owner record, made with the folder and removed after it. The folder itself is the line that
        a machine's sends stand in (R12 Am5.7), for up to a minute each. Innermost, and close-on-exec: no helper
        inherits it. Yields False when another holder outlasts `wait`, or when the record locked here is no longer the
        one at its path, naming the folder at its path.
        """
        try:
            descriptor = os.open(self.owner, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError:
            yield False
            return
        try:
            held, until = False, monotonic() + wait
            while not held:
                try:
                    fcntl.flock(descriptor, kind | fcntl.LOCK_NB)
                    held = True
                except BlockingIOError:
                    if monotonic() >= until:
                        break
                    sleep(0.01)
            if held:
                state, _, owner = self._identity()
                held = state == "owned" and os.path.samestat(os.fstat(descriptor), owner)
            yield held
        finally:
            os.close(descriptor)

    def remove(self):
        with self.hold(fcntl.LOCK_EX) as held:
            if not held:
                raise OSError("a live writer still holds the cross key-store files")
            self._retire()

    def _retire(self):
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

    Neither helper can cancel or version-fence a request whose sender has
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
    # How this store works without ever opening a window (SURFACE-20). A store that nobody has
    # examined names nothing here, and `admit` refuses it. No setting, flag or environment names one.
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
        if not self._helper_trusted():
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
            raise _unfinished_change(self.intent_directory.home)
        if self.noninteractive is None:
            raise _unavailable("noninteractive_unqualified")

    def qualified(self, *, maintenance=False):
        self.admit(maintenance=maintenance)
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
                    or self.intent_directory._identity()[0] not in ("owned", "safe_absent", "unfinished")):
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

    def kept_slots(self):
        """Slots whose fence record names a stored value. The adapter wrote each of them for this root."""
        if not self.intents.is_dir():
            return []
        states = (_fence_file(self.intents / name) for name in sorted(os.listdir(self.intents)) if name.endswith(".fence"))
        return [state[0] for state in states if state and state[1] != _ABSENT]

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
        """Every slot is confirmed absent and no intent is open. After a complete disable this holds again."""
        if any(self.observe(slot).outcome is not ReadOutcome.CONFIRMED_ABSENT
               for slot in ("anchor", "sentinel", "quota-migration")):
            return False
        try:
            return not self.intents.exists() or self.intent_directory._retirable() is not None
        except OSError:
            return False

    # -- reads and writes ---------------------------------------------------

    def _helper_trusted(self):
        return _trusted_helper(self.helper)

    def _command(self):
        return (str(self.helper),)

    def _run(self, args, payload=b"", pass_fds=()):
        try:
            return subprocess.run(
                (*self._command(), *args), input=payload, stdout=subprocess.PIPE,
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
        with self.intent_directory.hold(fcntl.LOCK_SH, _WRITER_WAIT) as held:
            return self._recovered(slot, repair=True) if held else Observation(ReadOutcome.UNKNOWN)

    def settle_leftovers(self):
        """What a dead writer left, as `status --repair` and `disable` finish it: {slot: outcome} of each open intent."""
        with self.maintenance() as grant:
            self.intent_directory.finish_creation()
            self._clear_staging()  # Its lock is released here, before a repair writes.
            return {slot: self.repair_intent(slot, grant).outcome.value for slot in self.intent_slots()}

    def _clear_staging(self):
        """Remove staging files that no writer owns any more (R8.2, 2026-12-23). They are never evidence.

        The maintenance exclusion alone does not shut out a live writer. Holding the adapter's files alone does.
        """
        with self.intent_directory.hold(fcntl.LOCK_EX) as held:
            names = sorted(os.listdir(self.intents)) if held and self.intents.is_dir() else []
            names = [name for name in names if self._abandoned(name)]
            for name in names:
                os.unlink(self.intents / name)
            if names:
                _sync_directory(self.intents)

    def _abandoned(self, name):
        """True for a dead writer's own staging file, None while its writer lives, False for anything else."""
        match = _STAGING.fullmatch(name)
        try:
            descriptor = os.open(self.intents / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError:
            return False
        try:
            info = os.fstat(descriptor)
            nonce = match[1] if match and match[2] == "staging" else None
            if (match is None or not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 4096):
                return False
            payload = os.pread(descriptor, 4097, 0)
            if not _staging_begins(payload, nonce):
                return False
            if info.st_nlink != 1:
                # Killed between the link and the unlink: the second name is the published intent, and nothing else.
                if nonce is None or info.st_nlink != 2:
                    return False
                published = self._intent_path(json.loads(payload)["slot"])
                if not os.path.samestat(info, published.lstat()):
                    return False
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return None
        except (OSError, ValueError):
            return False
        finally:
            os.close(descriptor)

    def foreign_entries(self):
        """Entries in the adapter's folder that no adapter wrote. They stay, and the person is told their names."""
        try:
            names = sorted(os.listdir(self.intents))
        except OSError:
            return []
        return [self.intents / name for name in names
                if not _PUBLISHED.fullmatch(name) and self._abandoned(name) is False]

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
            with self.intent_directory.hold(fcntl.LOCK_SH, _WRITER_WAIT) as held:
                return self._replace(slot, expected, successor) if held else WriteOutcome.UNKNOWN
        except OSError:
            return WriteOutcome.UNKNOWN

    def _replace(self, slot, expected, successor):
        """`replace` while it shares the adapter's files. Every staging file is made under this or `repair_intent`."""
        try:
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

    def _abandon_staging(self, staging, descriptor):
        """Clean up behind an exception already on its way out, which no cleanup failure may replace.

        `replace` and `_recovered` turn an OSError into UNKNOWN, so one raised here would
        swallow an interrupt. A name left behind keeps disable pending.
        """
        try:
            self._unlink_staging(staging, descriptor)
        except OSError:
            pass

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
            except BaseException:
                self._abandon_staging(staging, descriptor)
                raise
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
            # An interrupt can arrive after the replace, when the staging name is already gone.
            self._abandon_staging(staging, descriptor)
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


# The exact bytes of cross_secret_service.py and of cross_keychain.py that this adapter was reviewed with.
_CLIENT_SHA256 = "b80e168a28c35d380db75101ffedb90c703a7fd71bbe0db522edb04245af2f8a"
_KEYCHAIN_SHA256 = "5e6c4ca4efa888fa65e4ff0279794c2187f83b0053bfd52abe59403e84dd388d"


def _trusted_client(path, digest=None):
    """Whether `path` is the client this module shipped with, out of every other user's reach.

    It is not a root-owned system file. It is one file of this installation, as this module is, so it is
    trusted the way this module is: owned by this user or root, in a directory no other user can write, and
    byte for byte the reviewed client. A partial update, a swapped file or a symlink refuses. Someone who can
    write as this user could change this check too, and could ask the unlocked store directly.
    """
    try:
        folder = path.parent.lstat()
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        info = os.fstat(descriptor)
        if not (stat.S_ISDIR(folder.st_mode) and stat.S_ISREG(info.st_mode)) or any(
                item.st_uid not in (0, os.getuid()) or item.st_mode & 0o022 for item in (folder, info)):
            return False
        return sha256(os.pread(descriptor, 256 * 1024, 0)).hexdigest() == (digest or _CLIENT_SHA256)
    except OSError:
        return False
    finally:
        os.close(descriptor)


class _ReadServer:
    """One client process that answers this store's reads, one at a time, each by a new search.

    A process for every read was the cost of a message, not the read. Nothing is cached: a store that locks,
    changes or vanishes between two reads gives two different answers. Any fault ends the process, that read is
    UNKNOWN, and the next one starts afresh. Each answer first names its question, by a number that is never used
    again and by the slot, so an answer that was left behind is a fault and its value is not even read. Writes never come here: each is its own process under its lock (R8.2).
    """

    idle = 20  # A listener runs for days. Do not keep a quiet process beside it.

    def __init__(self, command, environment, timeout):
        self._command, self._environment, self._timeout = command, environment, timeout
        self._lock = RLock()  # A thread that was interrupted while it held this can still clean up.
        self._process = self._used = None
        self._number = 0
        atexit.register(self.close)

    def ask(self, slot):
        """(exit code, value) of one read. The code is None when nothing is known."""
        if not self._lock.acquire(timeout=self._timeout):
            return None, b""  # Another thread's read has not ended, or an interruption left the lock with it.
        try:
            if self._process is not None and monotonic() - self._used > self.idle:
                self._end()
            try:
                if self._process is None:
                    self._used = monotonic()
                    # Outside the terminal's process group: after Ctrl-C the command still reads the store to clean up.
                    self._process = subprocess.Popen(self._command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                     stderr=subprocess.DEVNULL, env=self._environment, bufsize=0,
                                                     start_new_session=True)
                # This read's own hold on it: `close` may end the process beside a read that does not finish.
                process, deadline = self._process, monotonic() + self._timeout
                self._number += 1
                question = b"%d %s\n" % (self._number, slot.encode("ascii"))
                process.stdin.write(question)
                if self._exactly(process, len(question), deadline) != question:
                    raise OSError
                head = self._exactly(process, 5, deadline)
                code, size = head[0], int.from_bytes(head[1:], "big")
                if size > 256 * 1024 or (size and code != client.OK):
                    raise OSError
                value = self._exactly(process, size, deadline)
                if select.select([process.stdout], [], [], 0)[0] and code in (
                        client.OK, client.ABSENT, client.LOCKED, client.SEVERAL):
                    raise OSError  # It said more than it was asked, or it is already gone.
            except (OSError, ValueError):
                self._end()
                return None, b""
            except BaseException:
                self._end()  # Ctrl-C between a question and its answer: that answer must never meet the next question.
                raise
            self._used = monotonic()
            if code not in (client.OK, client.ABSENT, client.LOCKED, client.SEVERAL):
                self._end()
            return code, value
        finally:
            self._lock.release()

    @staticmethod
    def _exactly(process, size, deadline):
        parts = bytearray()
        while len(parts) < size:
            left = deadline - monotonic()
            if left <= 0 or not select.select([process.stdout], [], [], left)[0]:
                raise OSError
            part = os.read(process.stdout.fileno(), size - len(parts))
            if not part:
                raise OSError
            parts += part
        return bytes(parts)

    def _end(self):
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.stdin.close()
            process.stdout.close()
            process.wait()

    def close(self):
        held = self._lock.acquire(timeout=self._timeout)
        try:
            self._end()  # Also without the lock: leaving must never hang, and the process holds nothing to lose.
        finally:
            if held:
                self._lock.release()


class _ClientStore(_PlatformStore):
    """Items behind one of Floati's own two client files. Both speak the same words and end with the same exit codes.

    A client never asks for a prompt and tells a locked store from an absent item. Only a completed search in an
    open store with no match is absence.
    """

    digest = None

    def __init__(self, root, helper, place):
        super().__init__(root, helper)
        self.place = str(place)  # The session bus, or the one keychain file.
        self._reads = None

    def _helper_trusted(self):
        return _trusted_client(self.helper, self.digest)

    def _command(self):
        # The interpreter already running this module, isolated from the caller's environment and directory.
        return (sys.executable, "-I", "-S", "-B", str(self.helper), self.place)

    def _lookup(self, slot):
        code, value = self._read(slot)
        if code == client.OK:
            return _decode(value)
        # Several matches, a malformed answer or a crash name no state.
        return Observation({client.ABSENT: ReadOutcome.CONFIRMED_ABSENT, client.LOCKED: ReadOutcome.LOCKED,
                            client.UNREACHABLE: ReadOutcome.UNREACHABLE}.get(code, ReadOutcome.UNKNOWN))

    def _read(self, slot):
        if self._reads is None:
            self._reads = _ReadServer((*self._command(), "serve", self.namespace), self.environment, self.timeout)
        return self._reads.ask(slot)

    def _issue(self, slot, successor, lock=None):
        fds = () if lock is None else (lock,)
        if successor is None:
            result = self._run(("delete", self.namespace, slot), pass_fds=fds)
        else:
            result = self._run(("write", self.namespace, slot), _wire(successor).encode(), pass_fds=fds)
        # These endings prove that no request is still on its way. After any other, one may be,
        # exactly as after a helper this adapter had to kill.
        if result is None or result is _KILLED or result.returncode in (
                client.OK, client.LOCKED, client.SEVERAL, client.UNREACHABLE):
            return result
        return _KILLED


class SecretServiceStore(_ClientStore):
    """Root-scoped Secret Service items on the user's session bus. See cross_secret_service.py for what crosses it."""

    # The client calls neither Prompt nor Unlock, so nothing it does can open a window. A locked store is an
    # answer, and a change that names a prompt is left unanswered and counts as unknown. Architect's R8.2
    # ruling, 24 December 2026, on tests/test_cross_secret_service.py and the trial with a real GNOME keyring:
    # docs/evidence/floati-30-store-modes-2026-12-24.md.
    noninteractive = "never-answers-a-prompt"

    @classmethod
    def probe(cls, root):
        helper = Path(__file__).with_name("cross_secret_service.py")
        if sys.platform != "linux" or not _trusted_client(helper):
            raise _unavailable()
        bus = Path("/run/user") / str(os.getuid()) / "bus"
        try:
            identity = bus.lstat()
        except OSError:
            raise _unavailable() from None
        if not stat.S_ISSOCK(identity.st_mode) or identity.st_uid != os.getuid():
            raise _unavailable()
        return cls(root, helper, bus)


class KeychainStore(_ClientStore):
    """Items in the user's login keychain, named by its path. See cross_keychain.py for who can read them."""

    # Each client process switches user interaction off before its first call and stops when macOS does not confirm it.
    # Architect's R8.2 ruling, 24 December 2026: with a really locked keychain on macOS 26.6.2 it refused or
    # stayed pending, and no window opened. macOS 27 follows in the owner's session. The evidence:
    # docs/evidence/floati-30-store-modes-2026-12-24.md.
    noninteractive = "interaction-switched-off"

    digest = _KEYCHAIN_SHA256

    @classmethod
    def probe(cls, root):
        helper = Path(__file__).with_name("cross_keychain.py")
        keychain = Path.home() / "Library/Keychains/login.keychain-db"
        if sys.platform != "darwin" or not _trusted_client(helper, cls.digest):
            raise _unavailable()
        try:
            metadata = keychain.lstat()
        except OSError:
            raise _unavailable() from None
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
            raise _unavailable()
        return cls(root, helper, keychain)
