"""Installed pairing status, exact-ID unpair, pair-material disposal and the SSH pairing window.

Every entry reaches the key store and inventory only through `cross_optin.open_backend`,
which refuses until the store is qualified. The words are the design's approved copy:
"Unpair results" and "Review, status and board" (docs/design/floati-2.0-cross-machine-2026-11-24.md).
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shlex
import stat

from .copy import register
from .cross_attended import endpoint_refusal
from .cross_gate import GateImage, replace_gate
from .cross_installed import _CONFIG, _create, _directory, _read
from .cross_keystore import ReadOutcome
from .cross_pair_adapter import PairWindow, open_pair_window, peer_process
from .cross_pair_storage import JournalOpenings, Opening, require_unpair_identity, unpair
from .cross_reserve import project
from .errors import ProtocolRefusal
from .framing import FrameError, decode_frames, encode_frame
from .quiet_window import NativeHost
from .root import FloatiRoot


PAIRS = "pairs"
WINDOW_RECORD = "pair-window"
_PARTS = ("store_item", "files", "gate")
_FILES_LIMIT = 8
_HEX16 = re.compile(r"[0-9a-f]{32}\Z")
_WINDOW_FIELDS = {"schema_version", "opening_id", "ceremony_token", "enable_id", "enable_generation", "path",
                  "deadline_us", "identity", "pid", "start_token"}


_UNPAIR = "cross unpair result"
_STATUS = "cross status row"
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("cross.unpair.revoked.new",
     'Unpaired here. This machine now refuses pair {pair} ("{label}"). The other machine was not notified. '
     "If it still lists this pairing, unpair it there too.", _UNPAIR),
    ("cross.unpair.key_files_remain",
     "This pair's key files are still on this disk. floati cross status --root {root} --repair or "
     "floati cross disable --root {root} removes them.", _UNPAIR + " and " + _STATUS),
    ("cross.unpair.revoked.already", "Already unpaired here. Nothing changed.", _UNPAIR),
    ("cross.unpair.absent.covered",
     "This machine has no record of a pair with that ID. Nothing changed. If you meant to remove a pair, check "
     "the ID. floati cross status --root {root} lists the pairs this machine holds.", _UNPAIR),
    ("cross.unpair.unknown.save_unconfirmed",
     "Floati could not confirm that the unpair was saved. {activity} Run the exact same command again. It uses "
     "the same retry key, so Floati will not apply this request twice.", _UNPAIR),
    ("cross.unpair.unknown.history_incomplete",
     "This machine's history cannot show whether a pair with that ID was ever recorded.", _UNPAIR),
    ("cross.unpair.unknown.history_incomplete.settled", "No pair with that ID is active here now.",
     _UNPAIR + " on settled current evidence"),
    ("cross.unpair.unknown.history_incomplete.rest",
     "Nothing changed. Check the ID against floati cross status --root {root}.", _UNPAIR),
    ("cross.unpair.conflict.already_unpaired",
     "Pair {pair} was already unpaired here by a request with a different retry key or reason. Nothing changed.",
     _UNPAIR),
    ("cross.unpair.conflict.still_active",
     "Pair {pair} is still active here. It belongs to an earlier cross-machine setup in this folder, so this "
     "request did not unpair it. Turning cross-machine off removes every active pairing in this folder, including "
     "this one. If you want to remove all of them, run floati cross disable --root {root}.", _UNPAIR),
    ("cross.unpair.activity.active", "This pair is still active here.", _UNPAIR + " current activity"),
    ("cross.unpair.activity.inactive", "This pair is not active here now.", _UNPAIR + " current activity"),
    ("cross.unpair.activity.unknown", "Floati cannot tell whether this pair is still active here.",
     _UNPAIR + " current activity"),
    ("cross.status.seen", '"{label}": paired here. The other machine last answered on {date}.', _STATUS),
    ("cross.status.date_unknown", "time unknown", _STATUS + " missing date"),
    ("cross.status.unconfirmed",
     'Paired here with "{label}". This machine has no saved answer from the other one.\n'
     "Pair ID: {pair}\n"
     "This machine cannot tell whether the other one saved this pair.\n"
     "\n"
     "Check the other screen you just used.\n"
     '  "Paired here" with this ID: both screens show this pair was saved. You can keep it.\n'
     '  "Nothing was paired here" for this attempt: remove the pair here, then try again.\n'
     "  Screen gone or uncertain: on the other machine, open a terminal in its enabled\n"
     "  Floati folder and check what it saved there:\n"
     '    floati cross status --root "$PWD"\n'
     "\n"
     "If you cannot match that result to this attempt, the other side is still unknown.\n"
     "You can choose to remove this local pair and pair again.\n"
     "\n"
     "To remove this pair here:\n"
     "  floati cross unpair --root {root} --pair-id {pair}\n"
     "To check what was saved here:\n"
     "  floati cross status --root {root}", _STATUS + " (OUT-ONE-SIDED on a fresh read)"),
    ("cross.status.unconfirmed.unverified",
     'Paired here with "{label}". This machine has no saved answer from the other one.\n'
     "Pair ID: {pair}", _STATUS + " without verified local material"),
    ("cross.status.reported",
     'Paired here with "{label}".\n'
     "The other machine said it saved the pairing first.\n"
     'Check its screen for "Paired here" and this pair ID.\n'
     "Pair ID: {pair}", _STATUS + " (OUT-PAIRED-JOIN on a fresh read)"),
)}


def _command_root(root):
    return shlex.quote(str(root.path))


def unpair_copy(state, reason, pair_id, label, active_here, root, material=None):
    """The approved unpair result, with the design's selection rules."""
    values = {"pair": pair_id, "label": label, "root": _command_root(root)}
    activity = COPY["cross.unpair.activity." + {True: "active", False: "inactive"}.get(active_here, "unknown")]
    if (state, reason) == ("unknown", "history_incomplete"):
        sentences = [COPY["cross.unpair.unknown.history_incomplete"]]
        # The second sentence only on settled current evidence; otherwise the explicit uncertainty.
        if active_here is False:
            sentences.append(COPY["cross.unpair.unknown.history_incomplete.settled"])
        sentences.append(COPY["cross.unpair.unknown.history_incomplete.rest"].format(**values))
        if active_here is None:
            sentences.append(activity)
        return " ".join(sentences)
    text = COPY[f"cross.unpair.{state}.{reason}"].format(activity=activity, **values)
    if (state, reason) == ("revoked", "new") and _measured_present(material):
        text += " " + COPY["cross.unpair.key_files_remain"].format(**values)
    return text


def _measured_present(material):
    """Key files measured on this disk: a store item or files observed present, not merely unproved."""
    return bool(material) and "present" in (material.get("store_item"), material.get("files"))


def status_copy(found, material, seen, root):
    """The approved status row for one pair, or None where the design gives this state no words."""
    activation = found["activation"] or {}
    values = {"pair": found["pair_id"], "label": activation.get("label"), "root": _command_root(root)}
    if found["state"] == "published":
        if activation.get("role") == "T":
            return COPY["cross.status.reported"].format(**values)
        if seen is not None:
            day = seen.get("utc_day")
            date = day if isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day) else (
                COPY["cross.status.date_unknown"])
            return COPY["cross.status.seen"].format(date=date, **values)
        # OUT-ONE-SIDED's decisions and commands only when the local pair is verified here.
        verified = set(material.values()) == {"present"}
        return COPY["cross.status.unconfirmed" if verified else "cross.status.unconfirmed.unverified"].format(**values)
    if found["state"] == "revoked" and _measured_present(material):
        return COPY["cross.unpair.key_files_remain"].format(**values)
    return None


def pair_slot(pair_id):
    return f"pair/{pair_id}"


class _Unknown(Exception):
    pass


def _owned_files(parent, pair_id):
    """The pair's directory descriptor and entry names, None when absent, or _Unknown.

    Only an owned private directory of owned single-link regular files is attributable.
    """
    try:
        fd = os.open(pair_id, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        return None, ()
    except OSError:
        raise _Unknown() from None
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise _Unknown()
        names = []
        with os.scandir(fd) as entries:
            for entry in entries:
                entry_info = os.stat(entry.name, dir_fd=fd, follow_symlinks=False)
                if (not stat.S_ISREG(entry_info.st_mode) or entry_info.st_uid != os.getuid()
                        or entry_info.st_nlink != 1 or len(names) >= _FILES_LIMIT):
                    raise _Unknown()
                names.append(entry.name)
        return fd, tuple(names)
    except BaseException:
        os.close(fd)
        raise


class PairMaterial:
    """One pair's installed material: the store item, the key-file directory and both gate entries."""

    def __init__(self, root, store, journal):
        self.store, self.journal = store, journal
        self.pairs = root.tenant_home / "cross" / PAIRS

    def observe(self, pair_id):
        return {"store_item": self._store(pair_id, dispose=False), "files": self._files(pair_id, dispose=False),
                "gate": self._gate(pair_id, dispose=False)}

    def dispose(self, pair_id, *, gate=True):
        """Remove what is attributable to a revoked pair and classify each part by readback.

        Disable's teardown already holds the journal lock and removes the gate itself.
        """
        return {"store_item": self._store(pair_id, dispose=True), "files": self._files(pair_id, dispose=True),
                "gate": self._gate(pair_id, dispose=True) if gate else self._gate(pair_id, dispose=False)}

    def _store(self, pair_id, *, dispose):
        slot = pair_slot(pair_id)
        try:
            seen = self.store.observe(slot)
            if dispose and seen.outcome is ReadOutcome.PRESENT:
                self.store.replace(slot, seen.value, None)
                seen = self.store.observe(slot)
        except (OSError, ValueError, ProtocolRefusal):
            return "unknown"
        if seen.outcome is ReadOutcome.CONFIRMED_ABSENT:
            return "confirmed_absent" if dispose else "absent"
        return "present" if seen.outcome is ReadOutcome.PRESENT and not dispose else "unknown"

    def _files(self, pair_id, *, dispose):
        try:
            with _directory(self.pairs) as parent:
                fd, names = _owned_files(parent, pair_id)
                if fd is None:
                    return "confirmed_absent" if dispose else "absent"
                try:
                    if not dispose:
                        return "present"
                    for name in names:
                        os.unlink(name, dir_fd=fd)
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.rmdir(pair_id, dir_fd=parent)
                os.fsync(parent)
                try:
                    os.stat(pair_id, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    return "confirmed_absent"
                return "unknown"
        except FileNotFoundError:
            return "confirmed_absent" if dispose else "absent"
        except (OSError, _Unknown, ProtocolRefusal):
            return "unknown"

    def _gate(self, pair_id, *, dispose):
        journal = self.journal
        try:
            if not dispose:
                return self._gate_state(pair_id)
            with journal._lock(exclusive=True):
                loaded = journal._load()
                if loaded is None or journal._maintenance_due():
                    return "unknown"
                records, _ = journal._verified(loaded[0])
                if (pair_id in project(records).active_pairs
                        or not any(row["kind"] == "cross_pair_revoked" and row.get("pair_id") == pair_id
                                   for row in records)):
                    return "unknown"
                raw = journal.storage.read("gate-state")
                if raw is not None and journal.storage.read(".gate-state.tmp") is None:
                    image = GateImage.decode(raw)
                    replace_gate(journal.storage, image, image.retire(pair_id))
                return {"absent": "confirmed_absent"}.get(self._gate_state(pair_id), "unknown")
        except (OSError, ValueError, FrameError, ProtocolRefusal):
            return "unknown"

    def _gate_state(self, pair_id):
        storage = self.journal.storage
        raw = storage.read("gate-state")
        if storage.read(".gate-state.tmp") is not None:
            return "unknown"
        if raw is None:
            return "absent"
        return "present" if pair_id in GateImage.decode(raw).pair_ids() else "absent"


def _backend(root):
    from .cross_optin import _journal, _plan, open_backend

    store, inventory = open_backend(root, _plan(root)["store"])
    journal, _ = _journal(root, store, inventory, approve=lambda phase, body: False)
    journal.installed_effects = inventory
    return store, journal


def _status_row(found, material, seen, root, usage):
    activation, revocation = found["activation"] or {}, found["revocation"] or {}
    return {"pair_id": found["pair_id"], "state": found["state"], "label": activation.get("label"),
            "role": activation.get("role"), "paired_receipt": activation.get("id"),
            "revoked_receipt": revocation.get("id"), "cause": revocation.get("cause"), "material": material,
            "usage": usage, "copy": status_copy(found, material, seen, root)}


def run_status(args):
    """A read of this root's pairs. `--repair` is the authorized maintenance pass."""
    from .cross_optin import repair_store

    root = FloatiRoot.open_direct_home(args.root)
    store_intents = repair_store(root) if args.repair else None
    store, journal = _backend(root)
    # The maintenance pass re-pins a restored reserve file; a plain status never does.
    ballast = journal.repair_restored_ballast() if args.repair else None
    material = PairMaterial(root, store, journal)
    view = journal.read_committed()
    now = datetime.now(timezone.utc)
    pairs, repaired = [], {}
    for pair_id in sorted({row["pair_id"] for row in view.records
                           if row["kind"] in {"cross_pair_active", "cross_pair_revoked"}}):
        found = journal.lookup_pair(pair_id, view=view)  # One read for the whole status.
        if args.repair and found["state"] == "revoked":
            repaired[pair_id] = material.dispose(pair_id)
        seen = next((row for row in view.records if row["kind"] == "cross_pair_seen"
                     and row.get("pair_id") == pair_id), None)
        label = (found.get("activation") or {}).get("label") or pair_id
        usage = pair_usage(view.records, pair_id, label, now=now)
        pairs.append(_status_row(found, material.observe(pair_id), seen, root, usage))
    from .cross_unit import listener_rows

    evidence = {"state": "read", "journal": view.state, "pending": view.pending, "pairs": pairs,
                "listener": listener_rows(journal.installed_effects, view.records)}
    if args.repair:
        evidence.update(state="repaired", repair={"store_intents": store_intents, "pairs": repaired,
                                                  "ballast": ballast})
    unsettled = view.pending or any(row["state"] == "pending" or "unknown" in row["material"].values()
                                    for row in pairs) or any("unknown" in parts.values() for parts in repaired.values())
    unsettled = unsettled or ballast == "refused"
    return ("degraded", evidence, 35) if unsettled else ("ok", evidence, 0)


def _active_here(journal, pair_id):
    try:
        view = journal.read_committed(require_settled=True)
    except (OSError, ProtocolRefusal):
        return None
    return None if view.pending else pair_id in project(view.records).active_pairs


def run_unpair(args):
    """Revoke one pair by its exact ID, then dispose of its material outside the revocation."""
    key = args.pair_id if args.idempotency_key is None else args.idempotency_key
    require_unpair_identity(args.pair_id, key)
    root = FloatiRoot.open_direct_home(args.root)
    store, journal = _backend(root)
    receipt = unpair(journal, args.pair_id, key)
    active_here = _active_here(journal, args.pair_id)
    evidence = {"state": receipt.state, "reason": receipt.reason, "pair_id": receipt.pair_id,
                "record_id": receipt.record_id, "active_here": active_here,
                # The session registry belongs to the session consumer; the revocation already denies new frames.
                "endpoints": "not_signalled"}
    remaining = None
    if receipt.state == "revoked":
        material = PairMaterial(root, store, journal)
        evidence["material"] = material.dispose(args.pair_id)
        remaining = material.observe(args.pair_id)
    label = ((journal.lookup_pair(args.pair_id).get("activation") or {}).get("label")
             if (receipt.state, receipt.reason) == ("revoked", "new") else None)
    evidence["copy"] = unpair_copy(receipt.state, receipt.reason, args.pair_id, label, active_here, root, remaining)
    if receipt.state == "conflict":
        return "refused", evidence, 20
    if receipt.state == "unknown" or "unknown" in evidence.get("material", {}).values():
        return "degraded", evidence, 35
    return "ok", evidence, 0


def window_directory(root):
    """The private directory of SSH pairing windows: the root's short channel directory (FLOATI-CROSS-SOCKET-PATH-1).

    A window beside the root had 3 bytes of sockaddr_un to spare under Puddle's own root for a 32-character user name.
    """
    from .cross_channel import private_channel_directory

    path = private_channel_directory(root.tenant_home / "cross")
    if path is None:
        raise endpoint_refusal()
    return path


@contextmanager
def publish_window(root, opening, window):
    """Name one live window for the relay: the opening, the socket, its deadline and this process."""
    from .cross_channel import channel_directory

    cross = root.tenant_home / "cross"
    if type(window) is not PairWindow or window.path.parent != channel_directory(cross):
        raise endpoint_refusal()
    window.require_path()
    try:
        token = NativeHost().identity(os.getpid())
    except (OSError, ValueError):
        token = None
    if not token:
        raise endpoint_refusal()
    record = encode_frame({
        "schema_version": 1, "opening_id": opening.opening_id, "ceremony_token": opening.token,
        "enable_id": opening.enable_id, "enable_generation": opening.enable_generation, "path": str(window.path),
        "deadline_us": round(window.deadline * 1_000_000), "identity": list(window.identity),
        "pid": os.getpid(), "start_token": token,
    })
    with _directory(cross) as fd:
        _create(fd, WINDOW_RECORD, record)
    try:
        yield
    finally:
        with _directory(cross) as fd:
            if _read(fd, WINDOW_RECORD) == record:
                os.unlink(WINDOW_RECORD, dir_fd=fd)
                os.fsync(fd)


def _integer(value):
    return type(value) is int and 0 <= value < 2**53


class WindowProvider:
    """The relay's scoped window: a live opening of this enable, an owned socket, and readback at each use."""

    def __init__(self, services):
        self.services = services
        self.cross = services.cross
        self.payload = self.row = self.window = None

    def open(self):
        return open_pair_window(self.current, self.verify)

    def _payload(self):
        with _directory(self.cross) as fd:
            payload = _read(fd, WINDOW_RECORD)
        if payload is None:
            raise endpoint_refusal()
        return payload

    def _row(self, payload):
        try:
            row, = decode_frames(payload)
        except (FrameError, ValueError):
            raise endpoint_refusal() from None
        if (not isinstance(row, dict) or set(row) != _WINDOW_FIELDS or encode_frame(row) != payload
                or row["schema_version"] != 1 or not isinstance(row["path"], str) or not isinstance(row["start_token"], str)
                or any(not isinstance(row[key], str) or not _HEX16.fullmatch(row[key])
                       for key in ("opening_id", "ceremony_token", "enable_id"))
                or not all(_integer(row[key]) for key in ("enable_generation", "deadline_us", "pid"))
                or not isinstance(row["identity"], list) or len(row["identity"]) != 4
                or not all(_integer(value) for value in row["identity"])):
            raise endpoint_refusal()
        return row

    def _require_scope(self, row):
        """Service readback: the launch configuration and a live opening of this settled enable."""
        services = self.services
        if services.launch_config is None:
            raise endpoint_refusal()
        with _directory(services.metadata) as fd:
            if _read(fd, _CONFIG) != services.launch_config:
                raise endpoint_refusal()
        config, = decode_frames(services.launch_config)
        if (row["enable_id"], row["enable_generation"]) != (config["enable_id"], config["enable_generation"]):
            raise endpoint_refusal()
        view = services.journal.read_committed(require_settled=True)
        state = project(view.records)
        opening = Opening(row["opening_id"], row["ceremony_token"], row["enable_id"], row["enable_generation"], "S")
        start = next((item for item in reversed(view.records) if item.get("phase") == "enable_started"), {})
        if ("enable_complete" not in state.phases or "disable_started" in state.phases
                or (start.get("enable_id"), start.get("enable_generation")) != (row["enable_id"], row["enable_generation"])
                or row["opening_id"] not in state.open_ceremonies
                or not JournalOpenings._owns_opening(view.records, opening)):
            raise endpoint_refusal()

    @staticmethod
    def _require_owner(row):
        try:
            live = NativeHost().matches(row["pid"], row["start_token"])
        except (OSError, ValueError, ProtocolRefusal):
            live = False
        if live is not True:
            raise endpoint_refusal()

    def current(self):
        payload = self._payload()
        row = self._row(payload)
        self._require_scope(row)
        self._require_owner(row)
        window = PairWindow.capture(Path(row["path"]), row["deadline_us"] / 1_000_000)
        from .cross_channel import channel_directory

        if window.path.parent != channel_directory(self.cross) or list(window.identity) != row["identity"]:
            raise endpoint_refusal()
        self.payload, self.row, self.window = payload, row, window
        return window

    def verify(self, window, stream):
        if window is not self.window or self._payload() != self.payload:
            return False
        self._require_scope(self.row)
        self._require_owner(self.row)
        return stream is None or peer_process(stream) == self.row["pid"]


# -- NET-CROSS-PRUNE-1: `floati cross prune`, a person's class-L act (design l.2882, l.2263, l.4211, l.2217) --------

_PRUNE = "cross prune result; DRAFT-OPUS 2026-12-14"
PRUNE_RECEIVED = register(
    "cross.prune.received", "Retired {count} received messages from {label} and saved them to {archive}.", _PRUNE)
PRUNE_RECEIVED_NONE = register(
    "cross.prune.received.none",
    "Nothing received from {label} can be retired yet. Only messages that are confirmed and finished here can be.",
    _PRUNE)
PRUNE_SENT = register("cross.prune.sent", "Retired the history of {count} messages sent to {label}.", _PRUNE)
PRUNE_SENT_WAITING = register(
    "cross.prune.sent.waiting",
    "History of messages sent to {label} can be retired only after {label} prunes its side and either machine "
    "sends or asks the other again, which carries that back. Then run the same command again here.",
    "cross prune result; DRAFT-OPUS 2026-12-14 (Addendum B, at composition)")
_STUCK = "cross prune result at the pair's cap with no frontier back; DRAFT-OPUS 2026-12-14 (Addendum B, at composition)"
PRUNE_SENT_STUCK = register(
    "cross.prune.sent.stuck",
    "This machine's history with {label} is full, so it cannot send the message that would let it retire what "
    "it sent. Nothing changed.", _STUCK + " (detail)")
PRUNE_SENT_STUCK_REMEDY = register(
    "cross.prune.sent.stuck.remedy",
    "Ask whoever uses {label} to prune there and then send or ask this machine anything; then run this command "
    "again. If that cannot happen, unpair and pair again.", _STUCK + " (remedy)")
_PRUNE_REFUSAL = "cross prune refusal; DRAFT-OPUS 2026-12-14"
PRUNE_ARCHIVE_EXISTS = register(
    "cross.prune.archive_exists",
    "{archive} already exists. Floati never overwrites an archive; choose a new file name. Nothing changed.",
    _PRUNE_REFUSAL)
PRUNE_ARCHIVE_INVALID = register(
    "cross.prune.archive_invalid",
    "{archive} cannot be used: its folder must exist, and it must be outside Floati's cross-machine folder. "
    "Nothing changed.", _PRUNE_REFUSAL)
PRUNE_PAIR_UNKNOWN = register(
    "cross.prune.pair_unknown", "No active pair here has the ID {pair}. Nothing changed.", _PRUNE_REFUSAL)
PRUNE_PENDING = register(
    "cross.prune.pending",
    "This folder's cross-machine record has a pending step, so nothing was pruned. Run floati cross status "
    "--root {root} --repair first.", _PRUNE_REFUSAL)
# The refusals' remedies: the same words as the journal's constants (a test keeps them byte-equal).
_PRUNE_REMEDY = "cross prune refusal remedy; accepted 2026-12-14"
PRUNE_ARCHIVE_EXISTS_REMEDY = register("cross.prune.archive_exists.remedy", "Choose a new file name.", _PRUNE_REMEDY)
PRUNE_ARCHIVE_INVALID_REMEDY = register(
    "cross.prune.archive_invalid.remedy",
    "Name a file in an existing folder outside Floati's cross-machine folder.", _PRUNE_REMEDY)
PRUNE_PAIR_UNKNOWN_REMEDY = register(
    "cross.prune.pair_unknown.remedy", "floati cross status --root ROOT lists the pairs this machine holds.",
    _PRUNE_REMEDY)
_NEVER = 2**53 - 1


def _incoming(role):
    """The direction this side receives: S receives what T sends, and T receives what S sends."""
    return "T-to-S" if role == "S" else "S-to-T"


def run_prune(args):
    """Retire confirmed history with one pair into a file the person names: what this side received, then sent.

    Every refusal comes before any change. Each step's retired rows are appended to the archive and synced, file
    and folder, before that step's successor is published. The archive's folder is checked once and pinned
    (`CrossJournal.named_archive`); the file is created exclusively in it when the first row is retired.
    """
    archive = Path(args.archive).expanduser()
    archive = archive if archive.is_absolute() else Path.cwd() / archive
    root = FloatiRoot.open_direct_home(args.root)
    _, journal = _backend(root)
    try:
        with journal.named_archive(archive) as named:
            return _prune(journal, args.pair_id, named, archive)
    except ProtocolRefusal as refusal:
        if refusal.code == "cross_prune_archive_exists":
            raise ProtocolRefusal("cross_prune_archive_exists", PRUNE_ARCHIVE_EXISTS.format(archive=archive),
                                  remedy=PRUNE_ARCHIVE_EXISTS_REMEDY) from None
        if refusal.code == "cross_prune_archive_invalid":
            raise ProtocolRefusal("cross_prune_archive_invalid", PRUNE_ARCHIVE_INVALID.format(archive=archive),
                                  remedy=PRUNE_ARCHIVE_INVALID_REMEDY) from None
        if refusal.code == "cross_publication_pending":
            raise ProtocolRefusal("cross_publication_pending",
                                  PRUNE_PENDING.format(root=_command_root(root))) from None
        raise


def _prune(journal, pair_id, named, archive):
    from .cross_authority import Capability

    view = journal.read_committed(require_settled=True)
    found = journal.lookup_pair(pair_id, view=view) if _HEX16.fullmatch(pair_id) else None
    activation = (found or {}).get("activation") or {}
    if found is None or found["state"] != "published" or activation.get("role") not in ("S", "T"):
        raise ProtocolRefusal("cross_prune_pair_unknown", PRUNE_PAIR_UNKNOWN.format(pair=pair_id),
                              remedy=PRUNE_PAIR_UNKNOWN_REMEDY)
    label = activation.get("label") or pair_id
    capability = Capability("L", pair_id, verb="prune")
    incoming = _incoming(activation["role"])
    outgoing = "S-to-T" if incoming == "T-to-S" else "T-to-S"
    lines, evidence = [], {"state": "unchanged", "pair_id": pair_id, "archive": None}
    prior = max((row["frontier"] for row in view.records if row["kind"] == "cross_prune_checkpoint"
                 and row.get("pair_id") == pair_id and row.get("direction") == incoming), default=0)
    received = [row for row in view.records if row["kind"] == "remote_inbound" and row.get("pair_id") == pair_id
                and row.get("direction") == incoming and row.get("delivery_seq", 0) > prior]
    if received:
        result = journal.prune_receiver(capability, incoming, _NEVER, archive=named)
        retired = result["frontier"] - prior
        if result["state"] == "compacted" and retired > 0:
            lines.append(PRUNE_RECEIVED.format(count=retired, label=label, archive=archive))
            evidence.update(state="pruned", archive=str(archive))
        else:
            lines.append(PRUNE_RECEIVED_NONE.format(label=label))
        evidence["received"] = {"direction": incoming, "frontier": result["frontier"], "retired": max(retired, 0)}
    floor, target, highest = journal.sender_retirable(pair_id, outgoing)
    if highest > floor:
        stuck = False
        if target > floor:
            journal.prune_sender(capability, outgoing, target, archive=named)
            lines.append(PRUNE_SENT.format(count=target - floor, label=label))
            evidence.update(state="pruned", archive=str(archive))
        elif sender_capped(journal.read_committed(require_settled=True).records, pair_id, outgoing):
            stuck = True
            lines.extend([PRUNE_SENT_STUCK.format(label=label), PRUNE_SENT_STUCK_REMEDY.format(label=label)])
        else:
            lines.append(PRUNE_SENT_WAITING.format(label=label))
        evidence["sent"] = {"direction": outgoing, "floor": target, "retired": target - floor, "stuck": stuck}
    evidence["copy"] = lines
    return "ok", evidence, 0


def sender_capped(records, pair, direction):
    """Whether this pair has no room for even the cheapest send this machine could make, so nothing can carry the
    peer's frontier back (Addendum A).

    Any new outbound books at least its replay price R (R8.3 l.1037, `max(S,R)`) and one slot. R depends on the
    message only through its key, verb and number; priced here with the shortest key, the shorter verb and the next
    number this scope could take, it is a floor on every send's cost. Read only. The rows come from a verified
    journal, so a row that cannot be priced is a defect and raises rather than quietly showing the waiting line.
    """
    from .cross_coordinates import envelope_id
    from .cross_delivery import sender_replay_price
    from .cross_reserve import Budget, _pair_within

    rows = [row for row in records if row["kind"] == "remote_outbound" and row.get("schema_version") == 2
            and row.get("pair_id") == pair and row.get("direction") == direction]
    if not rows:
        return False
    number = max(row["delivery_seq"] for row in rows) + 1
    cheapest = dict(rows[-1], idempotency_key="k", verb="ask", delivery_seq=number,
                    envelope_id=envelope_id(pair, direction, number))
    return not _pair_within(project(records), pair, Budget(sender_replay_price(cheapest), 1))


# -- NET-CROSS-STATUS-USAGE-1: each pair's data use against its limits, and a whole-day estimate ---------------

_USAGE = "cross status usage line; DRAFT-OPUS 2026-12-14"
USAGE = register("cross.status.usage", "{label}: {used} of {limit} MB and {records} of {record_limit} records used.",
                 _USAGE)
USAGE_DAYS_LEFT = register("cross.status.usage.days_left",
                           "At the recent rate, full in about {days} days. This is an estimate.", _USAGE)
USAGE_NO_RECENT = register("cross.status.usage.no_recent",
                           "No messages in the last 7 days, so no estimate of when it fills.", _USAGE)
USAGE_WARNING = register(
    "cross.status.usage.warning",
    "History with {label} is {pct}% full. Prune now, while sends can still carry the cleanup back: run floati "
    "cross prune on {label} first, then here after your next message to it.",
    "cross status usage line and doctor warning, at 80% of either limit; DRAFT-OPUS 2026-12-14 (Addendum A)")
_RECENT_DAYS = 7
_MEGABYTE = 1_000_000  # Addendum B: the label says MB, so the unit is decimal.


def _megabytes(count):
    """Bytes as decimal megabytes with one decimal place, as `cross.status.usage` shows them."""
    return f"{count / _MEGABYTE:.1f}"


def _message_time(row):
    """When a message of this pair happened: an outbound's sender time, an inbound's receipt time."""
    if row["kind"] == "remote_outbound" and row.get("schema_version") == 2:
        value = (row.get("envelope") or {}).get("sender_timestamp")
    elif row["kind"] == "remote_inbound":
        value = row.get("received_at")
    else:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def pair_usage(records, pair, label, *, now):
    """One pair's data use, as `admit` counts it (held completion credit included), and when it fills.

    The estimate is this pair's messages in the last 7 days times its average charge per message, in whole days
    rounded down; with no message in those 7 days there is none. Read only.
    """
    from .cross_reserve import COMPLETION_PRICE, PAIR_DATA_BUDGET, Budget

    state = project(records)
    used = state.pair_data.get(pair, Budget(0, 0))
    held = sum(len(delivery.remaining) for delivery in state.deliveries.values()
               if delivery.reserved and delivery.pair_id == pair)
    used_bytes, used_slots = used.bytes + held * COMPLETION_PRICE, used.slots + held
    times = [moment for moment in (_message_time(row) for row in records if row.get("pair_id") == pair)
             if moment is not None]
    recent = sum(now - timedelta(days=_RECENT_DAYS) <= moment <= now for moment in times)
    days = None
    if recent and times:
        per_day = recent / _RECENT_DAYS
        estimates = [int((limit - spent) / (per_day * spent / len(times)))
                     for limit, spent in ((PAIR_DATA_BUDGET.bytes, used_bytes), (PAIR_DATA_BUDGET.slots, used_slots))
                     if spent > 0]
        days = max(0, min(estimates)) if estimates else None
    # Addendum A: warn at 80% or more of either limit, in integers so the boundary is exact.
    warning = (used_bytes * 5 >= PAIR_DATA_BUDGET.bytes * 4) or (used_slots * 5 >= PAIR_DATA_BUDGET.slots * 4)
    percent = max(used_bytes * 100 // PAIR_DATA_BUDGET.bytes, used_slots * 100 // PAIR_DATA_BUDGET.slots)
    lines = [USAGE.format(label=label, used=_megabytes(used_bytes),
                          limit=_megabytes(PAIR_DATA_BUDGET.bytes), records=used_slots,
                          record_limit=PAIR_DATA_BUDGET.slots)]
    if warning:
        lines.append(USAGE_WARNING.format(label=label, pct=percent))
    lines.append(USAGE_NO_RECENT if days is None else USAGE_DAYS_LEFT.format(days=days))
    return {"data_bytes": used_bytes, "data_slots": used_slots, "limit_bytes": PAIR_DATA_BUDGET.bytes,
            "limit_slots": PAIR_DATA_BUDGET.slots, "recent_messages": recent, "days_left": days, "estimate": True,
            "percent_full": percent, "warning": warning, "copy": lines}


def history_warnings(root, *, now):
    """Each published pair at or over the warning line, as `(pair_id, label, usage)`: the doctor's read of the same
    view `cross status` reads. Read only; a root without a cross folder is never opened."""
    if not (root.tenant_home / "cross").is_dir():
        return []
    _, journal = _backend(root)
    view = journal.read_committed()
    warnings = []
    for pair_id in sorted({row["pair_id"] for row in view.records if row["kind"] == "cross_pair_active"}):
        found = journal.lookup_pair(pair_id, view=view)
        if found["state"] != "published":
            continue
        label = (found.get("activation") or {}).get("label") or pair_id
        usage = pair_usage(view.records, pair_id, label, now=now)
        if usage["warning"]:
            warnings.append((pair_id, label, usage))
    return warnings
