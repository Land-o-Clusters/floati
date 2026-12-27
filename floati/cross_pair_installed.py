"""Installed pairing status, exact-ID unpair, pair-material disposal and the SSH pairing window.

Every entry reaches the key store and inventory only through `cross_optin.open_backend`,
which refuses until the store is qualified. The words are the design's approved copy:
"Unpair results" and "Review, status and board" (docs/design/floati-2.0-cross-machine-2026-11-24.md).
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import shlex
import stat
import sys
from time import monotonic, sleep

from .copy import register
from .cross_attended import endpoint_refusal
from .cross_gate import GateImage, replace_gate
from .cross_installed import _CONFIG, _create, _directory, _read
from .cross_journal import pairing_capacity
from .cross_keystore import ReadOutcome
from .cross_pair_adapter import PairWindow, open_pair_window, peer_process
from .cross_pair_storage import JournalOpenings, Opening, require_unpair_identity, unpair
from .cross_records import MAX_TEARDOWN_NOTICES
from .cross_reserve import outline, project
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
     "This pair's key files are still on this disk. To try to remove them, run\n"
     "floati cross status --root {root} --repair\n"
     "To turn off cross-machine for this folder and remove all its active pairings, run\n"
     "floati cross disable --root {root}", _UNPAIR + " and " + _STATUS),
    ("cross.unpair.revoked.already", "Already unpaired here. Nothing changed.", _UNPAIR),
    ("cross.unpair.off", "Its pairs ended with it.", _UNPAIR + ", after cross.off; DRAFT-OPUS 2026-12-23"),
    ("cross.unpair.absent.covered",
     "This machine has no record of a pair with that ID. Nothing changed. If you meant to remove a pair, check "
     "the ID. To list the pairs this machine holds, run\nfloati cross status --root {root}", _UNPAIR),
    ("cross.unpair.unknown.save_unconfirmed",
     "Floati could not confirm that the unpair was saved. {activity} Run the exact same command again. It uses "
     "the same retry key, so Floati will not apply this request twice.", _UNPAIR),
    ("cross.unpair.unknown.history_incomplete",
     "This machine's history cannot show whether a pair with that ID was ever recorded.", _UNPAIR),
    ("cross.unpair.unknown.history_incomplete.settled", "No pair with that ID is active here now.",
     _UNPAIR + " on settled current evidence"),
    ("cross.unpair.unknown.history_incomplete.rest",
     "Nothing changed. To check the ID, run\nfloati cross status --root {root}", _UNPAIR),
    ("cross.unpair.conflict.already_unpaired",
     "Pair {pair} was already unpaired here by a request with a different retry key or reason. Nothing changed.",
     _UNPAIR),
    ("cross.unpair.conflict.still_active",
     "Pair {pair} is still active here. It belongs to an earlier cross-machine setup in this folder, so this "
     "request did not unpair it. Turning cross-machine off removes every active pairing in this folder, including "
     "this one. If you want to remove all of them, run\nfloati cross disable --root {root}", _UNPAIR),
    ("cross.unpair.activity.active", "This pair is still active here.", _UNPAIR + " current activity"),
    ("cross.unpair.activity.inactive", "This pair is not active here now.", _UNPAIR + " current activity"),
    ("cross.unpair.activity.unknown", "Floati cannot tell whether this pair is still active here.",
     _UNPAIR + " current activity"),
    ("cross.status.seen", '"{label}": paired here. The other machine last answered on {date}.', _STATUS),
    ("cross.status.seen.undated", '"{label}": paired here. Floati does not know when the other machine last answered.',
     _STATUS + " missing date; OPUS-RULED 2026-12-23"),
    ("cross.status.remaining", "This pair’s key files are still on this disk.", _STATUS + " DRAFT-OPUS 2026-12-22"),
    ("cross.status.folder", "This pair’s folder is still on this disk.",
     _UNPAIR + " and " + _STATUS + " DRAFT-OPUS 2026-12-22"),
    ("cross.status.data", "Some data for this pair is still on this disk.",
     _UNPAIR + " and " + _STATUS + " DRAFT-OPUS 2026-12-22"),
    ("cross.status.remove", "To try to remove it, run\nfloati cross status --root {root} --repair",
     _UNPAIR + " and " + _STATUS + " DRAFT-OPUS 2026-12-22"),
    ("cross.status.disable", "To turn off cross-machine for this folder and remove all its active pairings, run\n"
     "floati cross disable --root {root}", _UNPAIR + " and " + _STATUS + " DRAFT-OPUS 2026-12-22"),
    ("cross.status.repair", "This pair’s key files are still on this disk. To try to remove them, run\n"
     "floati cross status --root {root} --repair", _STATUS + " DRAFT-OPUS 2026-12-22"),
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


_NO_RECORD = register("cross.status.none", "This folder has no record of cross-machine use.",
                      _STATUS + "; DRAFT-OPUS 2026-12-23")
_CALLS_OUT = register("cross.status.calls_out", "Cross-machine is on for this folder. This machine only calls out.",
                      _STATUS + "; OPUS-RULED 2026-12-26")
_NEVER_FINISHED = register("cross.status.unfinished", "Turning on cross-machine use never finished for this folder.",
                           _STATUS + "; DRAFT-OPUS 2026-12-23")
_FINISH = register("cross.status.unfinished.resume", "To finish it, run\nfloati cross enable --root {root} --resume",
                   _STATUS + "; DRAFT-OPUS 2026-12-23")
_REMOVE = register("cross.status.unfinished.discard", "To remove that attempt, run\nfloati cross disable --root {root}",
                   _STATUS + "; DRAFT-OPUS 2026-12-23")


_AGAIN = register("cross.status.unfinished.again", "To finish it, run the same floati cross enable command again.",
                  _STATUS + ", stopped in the first write; DRAFT-OPUS 2026-12-24")


def _use_copy(root, journal, view, off):
    """Whether cross-machine is on, in words, where that is settled and not already plain from the pairs below."""
    from .cross_stop import OFF

    if off:
        return OFF
    if view.state == "absent":
        if journal.first_write_left():
            return "\n".join([_NEVER_FINISHED, _AGAIN, _REMOVE.format(root=_command_root(root))])
        return _NO_RECORD
    # A settled journal can still hold a start without its end: the next record was never begun.
    settled = not view.pending and {"enable_complete", "disable_started"} & set(outline(view.records).phases)
    unfinished = None if settled else unfinished_start(root, journal)
    return None if unfinished is None else "\n".join(unfinished)


def unfinished_start(root, journal):
    """A start that provably never completed: what happened, and the commands that finish or remove it."""
    left = journal.read_unfinished()
    if left is None:
        return None
    commands = [_REMOVE.format(root=_command_root(root))]
    if left == "resume":
        # The same plan has to be named again, so a start that listens needs its addresses.
        listen = "".join(" --listen " + shlex.quote(address) for address in journal.visible_start()["plan"]["listen"])
        commands.insert(0, _FINISH.format(root=_command_root(root)) + listen)
    return _NEVER_FINISHED, "\n".join(commands)


_ATTEMPT = "ordinary cross status, recorded local attempts · DRAFT-OPUS 2026-12-22"
_ATTEMPT_HEADING = register("cross.attempt.heading", "Recorded pairing attempt in this folder", _ATTEMPT)
_ATTEMPT_STOPPED = register("cross.attempt.stopped", "The attempt stopped before this machine saved a pair.", _ATTEMPT)
_ABSENT = register("cross.attempt.absent", "Nothing was paired here in this attempt. The other machine may have "
                   "paired alone. Check its pairing screen or status.", _ATTEMPT)
_GROUP = register("cross.attempt.group", "This folder records {count} attempts that ended without saving a pair here. "
                  "The other machine may have paired alone. Check its pairing screen or status.", _ATTEMPT)
_LOST = register("cross.attempt.lost", "If you lost the pairing screen", _ATTEMPT)
_UNRESOLVED = register("cross.attempt.unknown", "Floati cannot tell how this attempt ended from the records here. "
                       "Check the other machine too.", _ATTEMPT)


def _command_root(root):
    return shlex.quote(str(root.path))


def _remaining_copy(cleanup, values, material):
    if not getattr(material, "key_file", False):
        fact = COPY["cross.status.folder" if material.get("files") == "present" else "cross.status.data"]
        if cleanup in ("repair", "current"):
            fact += " " + COPY["cross.status.remove"].format(**values)
        if cleanup == "current":
            fact += "\n" + COPY["cross.status.disable"].format(**values)
        return fact
    if cleanup == "current":
        return COPY["cross.unpair.key_files_remain"].format(**values)
    if cleanup == "repair":
        return COPY["cross.status.repair"].format(**values)
    return COPY["cross.status.remaining"]


def unpair_copy(state, reason, pair_id, label, active_here, root, material=None, *, cleanup=None):
    """The approved unpair result, with the design's selection rules."""
    values = {"pair": pair_id, "label": label, "root": _command_root(root)}
    activity = COPY["cross.unpair.activity." + {True: "active", False: "inactive"}.get(active_here, "unknown")]
    if (state, reason) == ("unknown", "history_incomplete"):
        sentences = [COPY["cross.unpair.unknown.history_incomplete"]]
        # The second sentence only on settled current evidence; otherwise the explicit uncertainty.
        if active_here is False:
            sentences.append(COPY["cross.unpair.unknown.history_incomplete.settled"])
        sentences.append(COPY["cross.unpair.unknown.history_incomplete.rest"].format(**values))
        text = " ".join(sentences)
        return text + "\n" + activity if active_here is None else text
    text = COPY[f"cross.unpair.{state}.{reason}"].format(activity=activity, **values)
    if (state, reason) == ("revoked", "new") and _measured_present(material):
        text += " " + _remaining_copy(cleanup, values, material)
    return text


def _measured_present(material):
    """A store item or pair directory was observed present, not merely unproved."""
    return bool(material) and "present" in (material.get("store_item"), material.get("files"))


def _all_present(material):
    return all(material.get(part) == "present" for part in _PARTS)


def status_copy(found, material, seen, root, *, cleanup=None, verified=False):
    """The approved status row for one pair, or None where the design gives this state no words."""
    activation = found["activation"] or {}
    values = {"pair": found["pair_id"], "label": activation.get("label"), "root": _command_root(root)}
    if found["state"] == "published":
        if activation.get("role") == "T":
            return COPY["cross.status.reported"].format(**values)
        if seen is not None:
            day = seen.get("utc_day")
            if isinstance(day, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
                return COPY["cross.status.seen"].format(date=day, **values)
            return COPY["cross.status.seen.undated"].format(**values)
        # OUT-ONE-SIDED's decisions and commands only when the local pair is verified here.
        verified = verified is True and activation.get("role") == "S" and _all_present(material)
        return COPY["cross.status.unconfirmed" if verified else "cross.status.unconfirmed.unverified"].format(**values)
    if found["state"] == "revoked" and _measured_present(material):
        return _remaining_copy(cleanup, values, material)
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


class _ObservedMaterial(dict):
    """Retain the checked key filename for copy only. Even an empty directory needs disposal."""

    def __init__(self, store_item, files, gate):
        directory = isinstance(files, tuple)
        self.key_file = directory and "key.pem" in files
        super().__init__(store_item=store_item, files="present" if directory else files, gate=gate)


class PairMaterial:
    """One pair's installed material: the store item, the key-file directory and both gate entries."""

    def __init__(self, root, store, journal):
        self.store, self.journal = store, journal
        self.pairs = root.tenant_home / "cross" / PAIRS

    def observe(self, pair_id):
        return _ObservedMaterial(self._store(pair_id, dispose=False), self._files(pair_id, dispose=False),
                                 self._gate(pair_id, dispose=False))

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
                        return names
                    for name in sorted(names, key="token".__eq__):  # The last proof of whose they are goes last (R12 Am5.4).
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
                if raw is not None:
                    image = GateImage.decode(raw)
                    replace_gate(journal.storage, image, image.retire(pair_id))
                return {"absent": "confirmed_absent"}.get(self._gate_state(pair_id), "unknown")
        except (OSError, ValueError, FrameError, ProtocolRefusal):
            return "unknown"

    def _gate_state(self, pair_id):
        raw = self.journal.storage.read("gate-state")
        if raw is None:
            return "absent"
        return "present" if pair_id in GateImage.decode(raw).pair_ids() else "absent"


def _backend(root):
    from .cross_optin import _journal, _plan, open_backend

    store, inventory = open_backend(root, _plan(root)["store"])
    journal, _ = _journal(root, store, inventory, approve=lambda phase, body: False)
    journal.installed_effects = inventory
    return store, journal


def _within_teardown_capacity(records):
    used, limit = pairing_capacity(records)
    return used <= limit


def _cleanup_advice(root, view, candidates, *, absent=(), outside_checked=False):
    """Repair covers revoked IDs. Disable sees only the latest enable's inventory."""
    from .cross_optin import outside_seat
    from .cross_attended import approved_completion, verified_start
    from .cross_coordinates import refold_trust, semantic, trust_coordinate
    from .errors import FloatiError

    if not candidates or view.pending or view.state != "published":
        return {}
    try:
        trust = trust_coordinate(view.records)
        if trust is None or refold_trust(view.records) != trust:
            return {}
        revoked, active, earlier = {}, set(), set()
        scope = start = None
        enabled = False
        for row in view.records:
            kind = row["kind"]
            if kind == "cross_optin":
                phase = row["phase"]
                if phase == "enable_started":
                    start = verified_start(semantic(row))
                    if start["plan"]["root"] != str(root.tenant_home):
                        return {}
                    scope = start["enable_id"], start["enable_generation"]
                    active.clear()
                    enabled = False
                elif phase == "enable_complete":
                    enabled = semantic(row) == approved_completion(start)
                elif phase == "disable_started":
                    enabled = False
            elif kind in {"cross_pair_active", "cross_pair_revoked"}:
                if scope is None or (row["enable_id"], row["enable_generation"]) != scope:
                    return {}
                pair = row["pair_id"]
                if scope != trust[:2]:
                    earlier.add(pair)
                if kind == "cross_pair_active" and enabled and row["schema_version"] in (1, 2):
                    active.add(pair)
                elif kind == "cross_pair_revoked" and pair in active and row["schema_version"] == 1:
                    active.remove(pair)
                    revoked[pair] = scope
        eligible = candidates.intersection(revoked)
        if not eligible:
            return {}
        # Recovery sees the entire folder after stop publication. An earlier
        # pair outside the inventory may obstruct it unless measured absent.
        can_stop = enabled and earlier.issubset(absent) and _within_teardown_capacity(view.records)
        if not outside_checked:
            outside_seat(root)
        return {pair: "current" if can_stop and revoked[pair] == trust[:2] else "repair"
                for pair in eligible}
    except (FloatiError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        return {}


def _verified_pairs(root, store, journal, view, observations, state):
    """R12.S.1. Presence is enough for cleanup. Advice needs the exact installed identity."""
    from .cross_attended import approved_completion
    from .cross_coordinates import semantic
    from .cross_optin import _latest_start
    from .cross_pair_material import InstalledPairMaterial
    from .cross_pair_storage import PairBinding, PairEffects, PairGate
    from .errors import FloatiError

    if (view.pending or view.state != "published" or "enable_complete" not in state.phases
            or "disable_started" in state.phases):
        return set()
    candidates = [found["activation"] for found, material, seen, _ in observations
                  if found["state"] == "published" and seen is None and found["activation"].get("role") == "S"
                  and found["pair_id"] in state.active_pairs and _all_present(material)]
    if not candidates:
        return set()

    verified = set()
    failures = (FloatiError, OSError, ValueError, KeyError, TypeError, AttributeError)
    try:
        start = _latest_start(view.records)
        if start is None or start["plan"]["root"] != str(root.tenant_home):
            return set()
        completion = approved_completion(start)
        if not any(row.get("phase") == "enable_complete" and semantic(row) == completion for row in view.records):
            return set()
        current = [record for record in candidates if record["enable_id"] == start["enable_id"]
                   and record["enable_generation"] == start["enable_generation"]]
        if not current:
            return set()
        # The read side of InstalledPairMaterial.prove, sharing one original ID
        # across this batch. A compacted view has a different ID (Am5.13).
        with store.exclude(root), journal._read_lock(exclusive=True) as lock:
            if lock != "locked":
                return set()
            journal._check_root_binding(root)
            original = journal.pair_journal_id()
            effects = PairEffects(PairGate(journal.storage), InstalledPairMaterial(root, store, journal))
            for record in current:
                try:
                    binding = effects.require_record(original, record)
                except failures:
                    continue
                if isinstance(binding, PairBinding):
                    verified.add(record["pair_id"])
        # A stop or change during observation invalidates the entire batch.
        if verified and journal.read_committed(require_settled=True) != view:
            return set()
    except failures:
        return set()
    return verified


def _status_row(found, material, seen, root, usage, cleanup, *, stopped, verified):
    activation, revocation = found["activation"] or {}, found["revocation"] or {}
    if stopped or found["state"] != "published":
        # A recorded stop blocks fresh sends even before a published pair is revoked.
        lines = usage["copy"][:1]
        if usage["warning"]:
            lines.append(USAGE_FULL.format(pct=usage["percent_full"]))
        usage = dict(usage, copy=lines)
    return {"pair_id": found["pair_id"], "state": found["state"], "label": activation.get("label"),
            "role": activation.get("role"), "paired_receipt": activation.get("id"),
            "revoked_receipt": revocation.get("id"), "cause": revocation.get("cause"), "material": material,
            "usage": usage, "copy": status_copy(found, material, seen, root, cleanup=cleanup, verified=verified)}


def _attempt_counts(root, records):
    """Count only complete local opening/closure histories in attended enable order."""
    from .cross_attended import approved_completion, verified_start
    from .cross_coordinates import semantic
    from .cross_records import priced_frame

    # A compacted activation can have lost its opening. A revocation never
    # cancels the fact of a save. Neither exchanged ceremony IDs nor labels
    # identify the local opening.
    saved = {}
    for row in records:
        if row["kind"] == "cross_pair_active":
            owner = row["enable_id"], row["enable_generation"]
            saved[row["pair_id"]] = (row["opening_id"], row["ceremony_token"], owner)
        elif row["kind"] == "cross_pair_revoked" and row["pair_id"] not in saved:
            return None
    bindings = set(saved.values())
    saved_ids = {key for key, _, _ in bindings}
    saved_tokens = {token for _, token, _ in bindings}

    counts = Counter()
    openings, tokens = {}, set()
    start = scope = None
    enabled = stopping = False
    for row in records:
        kind = row["kind"]
        if kind not in {"cross_optin", "cross_ceremony_opened", "cross_ceremony_closed"}:
            continue
        phase = row.get("phase") if kind == "cross_optin" else None
        identity = row["enable_id"], row["enable_generation"]
        if phase == "enable_started":
            start = verified_start(semantic(row))
            if start["plan"]["root"] != str(root.tenant_home):
                return None
            scope = identity
            enabled = stopping = False
            continue
        if identity != scope or type(identity[1]) is not int:
            return None
        if kind == "cross_optin":
            if phase == "enable_complete":
                if enabled or stopping or semantic(row) != approved_completion(start):
                    return None
                enabled = True
            elif phase == "disable_started":
                stopping = True
            elif phase == "disable_complete":
                scope = None
            continue

        key, token = row["ceremony_id"], row["ceremony_token"]
        if kind == "cross_ceremony_opened":
            if (not enabled or stopping or type(row["schema_version"]) is not int or row["schema_version"] != 1
                    or row["id"] != f"cross-ceremony-opened-{key}" or key == token
                    or not _HEX16.fullmatch(key) or not _HEX16.fullmatch(token)
                    or token in tokens or key in openings):
                return None
            tokens.add(token)
            openings[key] = (scope, token)
        else:
            priced_frame(semantic(row), row["seq"], row["prev"])
            # An interrupted disable can leave the opening for its original writer to close.
            if (openings.pop(key, None) != (scope, token) or (row["cause"] == "disabled" and not stopping)
                    or key in saved_ids or token in saved_tokens):
                return None
            counts[row["cause"]] += 1

    # Activations consume their exact openings without an abort record.
    outstanding = any((key, token, owner) not in bindings for key, (owner, token) in openings.items())
    return counts, outstanding


def _attempt_status(root, journal, view):
    """Ordinary installed reader only. Never settle a prefix or select a caller's attempt."""
    from .cross_coordinates import refold_trust, trust_coordinate
    from .errors import FloatiError

    rows = view.records
    if not any(r["kind"] in {"cross_ceremony_opened", "cross_ceremony_closed"} for r in rows):
        return None
    unknown = {"copy": [_LOST, _UNRESOLVED]}
    if view.pending or view.state != "published" or journal._fixture_mode or not journal._root_providers_present():
        return unknown
    try:
        # Live openings require a modern anchor. Ordinary settlement checked
        # its coordinate under exclusion. Check the history before any carried
        # checkpoint against that same fold without reading the store again.
        trust = trust_coordinate(rows)
        if trust is None or refold_trust(rows) != trust:
            return unknown
        result = _attempt_counts(root, rows)
    except (FloatiError, KeyError, TypeError, ValueError):
        return unknown
    if result is None:
        return unknown
    counts, outstanding = result
    if not counts:
        return unknown if outstanding else None
    total = sum(counts.values())
    lines = [_ATTEMPT_HEADING, _ATTEMPT_STOPPED, _ABSENT] if total == 1 else [_GROUP.format(count=total)]
    if outstanding:
        lines.extend(unknown["copy"])
    return {"causes": dict(counts), "copy": lines}


def _receipt_retry(view, state, observations, absent):
    """Identify an interrupted stop after unpair. Only disable can prove its inventory."""
    from .cross_attended import approved_completion
    from .cross_coordinates import refold_trust, semantic, trust_coordinate
    from .cross_reserve import obligations
    from .errors import FloatiError

    if (view.state != "published" or len(absent) != len(observations)
            or any(found["state"] != "revoked" for found, *_ in observations)
            or [step for step, _ in obligations(state)] != ["receipt", "disable_complete"]):
        return False
    try:
        rows = view.records
        trust = trust_coordinate(rows)
        if trust is None or refold_trust(rows) != trust:
            return False
        begin = max(i for i, row in enumerate(rows) if row.get("phase") == "enable_started")
        scope = rows[begin:]
        start = scope[0]
        if start["schema_version"] != 2 or (start["enable_id"], start["enable_generation"]) != trust[:2]:
            return False
        completion = approved_completion(start)
        if not any(semantic(row) == completion for row in scope if row.get("phase") == "enable_complete"):
            return False

        # A stopped history can predate admission limits. Test its minimum,
        # leaving any actual extra items for the writer to prove.
        used, limit = pairing_capacity(scope, reserve_migration=False)
        for row in scope:
            if row.get("phase") == "disable_started":
                return used <= limit and row["trust_head"] == trust[3]
            if row["kind"] in {"cross_pair_active", "cross_pair_revoked"}:
                if (row["enable_id"], row["enable_generation"]) != trust[:2] or row["schema_version"] not in (1, 2):
                    return False
    except (FloatiError, KeyError, TypeError, ValueError):
        return False
    return False


def run_status(args):
    """A read of this root's pairs. `--repair` is the authorized maintenance pass."""
    from .cross_optin import repair_store
    from .cross_stop import marker_gone, off_lines, stop_lines

    root = FloatiRoot.open_direct_home(args.root)
    store_intents = repair_store(root) if args.repair else None
    store, journal = _backend(root)
    # The maintenance pass re-pins a restored reserve file; a plain status never does.
    ballast = journal.repair_restored_ballast() if args.repair else None
    material = PairMaterial(root, store, journal)
    view = journal.read_committed()
    stopped_view = journal.read_off() if view.pending else None  # After a complete stop no other read is settled.
    off = stopped_view is not None
    view = stopped_view if off else view
    now = datetime.now(timezone.utc)
    observations, repaired = [], {}
    for pair_id in sorted({row["pair_id"] for row in view.records
                           if row["kind"] in {"cross_pair_active", "cross_pair_revoked"}}):
        found = journal.lookup_pair(pair_id, view=view)  # One read for the whole status.
        if args.repair and found["state"] == "revoked":
            repaired[pair_id] = material.dispose(pair_id, gate=not off)  # A complete stop took the gate with it.
        seen = next((row for row in view.records if row["kind"] == "cross_pair_seen"
                     and row.get("pair_id") == pair_id), None)
        label = (found.get("activation") or {}).get("label") or pair_id
        usage = pair_usage(view.records, pair_id, label, now=now)
        observed = material.observe(pair_id)
        observations.append((found, observed, seen, usage))

    candidates = {found["pair_id"] for found, material, _, _ in observations
                  if found["state"] == "revoked" and _measured_present(material)}
    absent = {found["pair_id"] for found, material, _, _ in observations
              if all(material.get(part) == "absent" for part in _PARTS)}
    cleanup = _cleanup_advice(root, view, candidates, absent=absent, outside_checked=args.repair)
    state = outline(view.records)
    stopped = "disable_started" in state.phases
    verified = _verified_pairs(root, store, journal, view, observations, state)
    pairs = [_status_row(found, material, seen, root, usage, cleanup.get(found["pair_id"]),
                         stopped=stopped, verified=found["pair_id"] in verified)
             for found, material, seen, usage in observations]
    from .cross_unit import listener_rows

    staging = None
    if args.repair:
        from .cross_pair_material import kept_folders, recover_dead_pairings

        staging = recover_dead_pairings(root.tenant_home / "cross", store, journal,
                                        locked_records=view.records if off else None)
    evidence = {"state": "read", "journal": view.state, "pending": view.pending, "pairs": pairs,
                "listener": listener_rows(journal.installed_effects, view.records)}
    allow_retry = not view.pending and stopped and (
        # Keep the original retry policy for one notice cohort. Larger histories
        # still need the fully unpaired, independently checked receipt path.
        pairing_capacity(view.records)[0] <= MAX_TEARDOWN_NOTICES
        or (not args.repair and _receipt_retry(view, state, observations, absent)))
    marker = "disable_complete" not in state.phases or not marker_gone(store, root)
    lines = stop_lines(root, view.records, uncertain=view.pending, allow_retry=allow_retry, off=off, marker=marker)
    if lines:
        evidence["stop"] = lines
    use = _use_copy(root, journal, view, off)
    if use:
        evidence["copy"] = use
    if off:
        from .cross_optin import _latest_start, _pairs_ended

        evidence["pairs_ended"] = _pairs_ended(view.records, _latest_start(view.records))
        evidence.update(stop=off_lines(view.records, evidence["pairs_ended"], marker=marker), stop_detail=lines)
    if not args.repair:
        attempts = _attempt_status(root, journal, view)
        if attempts:
            evidence["pairing_attempts"] = attempts
    if args.repair:
        by_hand = kept_folders(root.tenant_home / "cross", view.records) if staging == "unknown" else []
        evidence.update(state="repaired", repair={"store_intents": store_intents, "pairs": repaired,
                                                  "ballast": ballast, "staging": staging,
                                                  **({"remove_by_hand": by_hand} if by_hand else {})})
    unsettled = view.pending or any(row["state"] == "pending" or "unknown" in row["material"].values()
                                    for row in pairs) or any("unknown" in parts.values() for parts in repaired.values())
    unsettled = unsettled or ballast == "refused" or staging == "unknown"
    if (not unsettled and view.state == "published" and "enable_complete" in state.phases
            and not stopped and not evidence["listener"] and not use):
        evidence["copy"] = _CALLS_OUT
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
    from .cross_journal import TRAFFIC_LOCK_WAIT
    from .cross_stop import OFF

    journal.lock_wait = TRAFFIC_LOCK_WAIT  # A busy listener must not make a stop refuse.
    off = journal.read_off()
    if off is not None:
        known = any(row.get("pair_id") == args.pair_id for row in off.records)
        return "ok", {"state": "revoked" if known else "absent", "reason": "already" if known else "covered",
                      "pair_id": args.pair_id, "record_id": None, "active_here": False, "endpoints": "not_signalled",
                      "copy": f"{OFF} {COPY['cross.unpair.off']}"}, 0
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
    cleanup = None
    if label is not None:
        from .cross_inbox import unfinished_of

        view = journal.read_committed()
        evidence["not_finished"] = unfinished_of(view.records, args.pair_id)
        if _measured_present(remaining):
            # This receipt has no observations of other pairs. Do not probe them.
            cleanup = _cleanup_advice(root, view, {args.pair_id}).get(args.pair_id)
    evidence["copy"] = unpair_copy(receipt.state, receipt.reason, args.pair_id, label, active_here, root,
                                   remaining, cleanup=cleanup)
    if evidence.get("not_finished"):
        separator = "\n" if "\n" in evidence["copy"] else " "
        evidence["copy"] += separator + counted(NOT_FINISHED, NOT_FINISHED_SINGLE, evidence["not_finished"], label=label)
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


_HEX_TEXT, _DIGITS = (rb"[0-9a-f]*", rb"[0-9a-f]{32}"), (rb"[0-9]*", rb"[0-9]+")
_TEXT = (rb'(?:[^"\\\x00-\x1f]|\\.)*\\?', rb'(?:[^"\\\x00-\x1f]|\\.)*')
_WINDOW_TEXT = (  # The exact frame `publish_window` writes: its literal bytes, and (any start, the whole) of each value.
    b'{"ceremony_token":"', _HEX_TEXT, b'","deadline_us":', _DIGITS, b',"enable_generation":', _DIGITS,
    b',"enable_id":"', _HEX_TEXT, b'","identity":[', (rb"[0-9,]*", rb"[0-9]+(?:,[0-9]+){3}"), b'],"opening_id":"', _HEX_TEXT,
    b'","path":"', _TEXT, b'","pid":', _DIGITS, b',"schema_version":1,"start_token":"', _TEXT, b'"}\n')


def _unfinished_window(payload):
    """Whether these bytes are the start of a window record and not a whole one. No relay ever read it."""
    for part in _WINDOW_TEXT:
        if isinstance(part, bytes):
            if len(payload) < len(part):
                return part.startswith(payload)
            if not payload.startswith(part):
                return False
            payload = payload[len(part):]
            continue
        start, whole = part
        value = re.match(start, payload)[0]
        payload = payload[len(value):]
        if payload and not re.fullmatch(whole, value):
            return False
    return False


_OPEN_WINDOWS = set()  # The records of the shows that this process still has open.


def clear_dead_window(cross):
    """Remove the record and socket of an SSH show whose process is gone, or a record cut short in its write.

    A live or unreadable one stays. The caller holds the ceremony lock or has published the stop, so no show can be
    starting beside it.
    """
    from .cross_channel import channel_directory

    if not os.path.lexists(cross / WINDOW_RECORD):
        return True
    windows = channel_directory(cross)  # Before the lock: reading the key takes the same lock.
    with _directory(cross) as fd:
        try:
            payload = _read(fd, WINDOW_RECORD)
            if payload is None:
                return True
            row = None if _unfinished_window(payload) else WindowProvider._row(payload)
            ended = row is None or (row["pid"] == os.getpid() and payload not in _OPEN_WINDOWS)
            if not ended and NativeHost().matches(row["pid"], row["start_token"]) is not False:
                return False
        except (OSError, ValueError, ProtocolRefusal):
            return False
        path = Path(row["path"]) if row else None
        if path is not None and path.parent == windows:
            try:
                info = path.lstat()
                if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.geteuid():
                    path.unlink()
            except FileNotFoundError:
                pass
        os.unlink(WINDOW_RECORD, dir_fd=fd)
        os.fsync(fd)
    return True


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
    if not clear_dead_window(cross):
        raise endpoint_refusal()  # A live show's record, or a file that Floati did not write.
    _OPEN_WINDOWS.add(record)
    try:
        with _directory(cross) as fd:
            _create(fd, WINDOW_RECORD, record)
        yield
    finally:
        _OPEN_WINDOWS.discard(record)
        with _directory(cross) as fd:
            left = _read(fd, WINDOW_RECORD)
            if left is not None and record.startswith(left):  # Whole, or cut short by a full disk.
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

    @staticmethod
    def _row(payload):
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

_ONE_OF = "; the words for a count of one, DRAFT-OPUS 2026-12-23"
_PRUNE = "cross prune result; DRAFT-OPUS 2026-12-14"
PRUNE_RECEIVED = register(
    "cross.prune.received", "Retired {count} received messages from {label} and saved them to {archive}.", _PRUNE)
PRUNE_RECEIVED_SINGLE = register(
    "cross.prune.received.single", "Retired 1 received message from {label} and saved it to {archive}.", _PRUNE + _ONE_OF)
PRUNE_RECEIVED_NONE = register(
    "cross.prune.received.none",
    "Nothing received from {label} can be retired yet. Only messages that are confirmed and finished here can be.",
    _PRUNE)
# OPUS-RULED 2026-12-23 (R12 Am5.16). "Not acknowledged" is true even of an answer that `ask` showed.
NOT_FINISHED = register("cross.ended.not_finished",
                        "{count} messages from {label} were not acknowledged here. Floati no longer shows them.",
                        "cross unpair and cross disable result; OPUS-RULED 2026-12-23")
NOT_FINISHED_SINGLE = register("cross.ended.not_finished.single",
                               "1 message from {label} was not acknowledged here. Floati no longer shows it.",
                               "cross unpair and cross disable result; count of one, OPUS-RULED 2026-12-23")


def counted(many, single, count, **values):
    """A sentence with a count in it, in its singular words when the count is one."""
    return (single if count == 1 else many).format(count=count, **values)
_WITHDRAW = "cross prune, messages without a receipt; DRAFT-OPUS 2026-12-22"
OPEN_SENDS_LINE = register(
    "cross.prune.open", "{count} messages to {label} have no receipt. They keep their place until they are delivered or "
    "withdrawn.", _WITHDRAW)
OPEN_SENDS_SINGLE = register(
    "cross.prune.open.single", "1 message to {label} has no receipt. It keeps its place until it is delivered or "
    "withdrawn.", _WITHDRAW + _ONE_OF)
OPEN_SEND = register("cross.prune.open.one", "{time}, to {node}, key {key}", _WITHDRAW)
OPEN_MORE = register("cross.prune.open.more", "and {count} more", _WITHDRAW)
OPEN_REMEDY = register("cross.prune.open.remedy",
                       "To deliver one, run its command again. To give up all of them, run: {command} While {label}'s "
                       "history is full it takes none of these: withdraw them, or prune there first.", _WITHDRAW)
OPEN_LOST = register(
    "cross.prune.open.lost",
    "{count} messages to {label} can no longer be settled, because this folder was restored to an earlier state. To free "
    "their place, unpair and pair again.", _WITHDRAW)
OPEN_LOST_SINGLE = register(
    "cross.prune.open.lost.single",
    "1 message to {label} can no longer be settled, because this folder was restored to an earlier state. To free "
    "its place, unpair and pair again.", _WITHDRAW + _ONE_OF)
WITHDRAWN = register("cross.prune.withdrawn",
                     "{count} withdrawn: {label} never received them and now never will.", _WITHDRAW)
WITHDRAWN_SINGLE = register("cross.prune.withdrawn.single",
                            "1 withdrawn: {label} never received it and now never will.", _WITHDRAW + _ONE_OF)
WITHDRAW_ARRIVED = register("cross.prune.withdraw.arrived", "{count} had arrived after all.", _WITHDRAW)
WITHDRAW_REFUSED = register("cross.prune.withdraw.refused", "{count} had been refused there already.", _WITHDRAW)
WITHDRAW_USED = register(
    "cross.prune.withdraw.used",
    "{count} numbers already belong to other messages on {label}, because this folder was restored to an earlier state. To free "
    "their place, unpair and pair again.", _WITHDRAW)
WITHDRAW_USED_SINGLE = register(
    "cross.prune.withdraw.used.single",
    "1 number already belongs to another message on {label}, because this folder was restored to an earlier state. To free "
    "its place, unpair and pair again.", _WITHDRAW + _ONE_OF)
WITHDRAW_NEVER = register(
    "cross.prune.withdraw.never", "If {label} will not come back, end the pair: {command}", _WITHDRAW)
WITHDRAW_LEFT = register("cross.prune.withdraw.left", "{count} are still open. Run the same command again.", _WITHDRAW)
WITHDRAW_LEFT_SINGLE = register("cross.prune.withdraw.left.single", "1 is still open. Run the same command again.",
                                _WITHDRAW + _ONE_OF)
WITHDRAW_NO_ROUTE = register(
    "cross.prune.withdraw.no_route",
    "This machine cannot open a connection to {label}. Run the same command again while {label} is connected here.", _WITHDRAW)
WITHDRAW_UNREACHED = register("cross.prune.withdraw.unreached",
                              "Floati could not reach {label}, so nothing was withdrawn.", _WITHDRAW)
_STOPPED = "cross prune, what holds received messages back; DRAFT-OPUS 2026-12-22"
RECEIVED_MISSING = register(
    "cross.prune.received.missing",
    "{count} messages from {label} never arrived here. What came after them cannot be retired yet. On {label}, run floati "
    "cross prune with --withdraw, then run this again.", _STOPPED)
RECEIVED_MISSING_SINGLE = register(
    "cross.prune.received.missing.single",
    "1 message from {label} never arrived here. What came after it cannot be retired yet. On {label}, run floati "
    "cross prune with --withdraw, then run this again.", _STOPPED + _ONE_OF)
RECEIVED_ANSWER = register(
    "cross.prune.received.answer",
    "An answer to {label} has no receipt yet, so its question stays here. Run that reply again, or withdraw it with "
    "--withdraw.", _STOPPED)
RECEIVED_ANSWER_LOST = register(
    "cross.prune.received.answer.lost",
    "An answer to {label} can no longer be settled, because this folder was restored to an earlier state, so its question "
    "stays here. To free its place, unpair and pair again.", _STOPPED)
RECEIVED_REJECTION = register(
    "cross.prune.received.rejection",
    "Floati cannot prove {count} rejected messages from {label} in its hold record, so they stay here.", _STOPPED)
RECEIVED_REJECTION_SINGLE = register(
    "cross.prune.received.rejection.single",
    "Floati cannot prove 1 rejected message from {label} in its hold record, so it stays here.", _STOPPED + _ONE_OF)
RETIRED_BEFORE = register(
    "cross.prune.received.retired.before",
    "{count} messages are for {node}, which is retired here and did not finish them. This finishes them and saves them to "
    "{archive}.", _STOPPED)
RETIRED_AFTER = register(
    "cross.prune.received.retired",
    "{count} messages were for {node}, which is retired here and did not finish them. They are in {archive}.", _STOPPED)
RETIRED_BEFORE_SINGLE = register(
    "cross.prune.received.retired.before.single",
    "1 message is for {node}, which is retired here and did not finish it. This finishes it and saves it to "
    "{archive}.", _STOPPED + _ONE_OF)
RETIRED_AFTER_SINGLE = register(
    "cross.prune.received.retired.single",
    "1 message was for {node}, which is retired here and did not finish it. It is in {archive}.", _STOPPED + _ONE_OF)
PRUNE_SENT = register("cross.prune.sent", "Retired the history of {count} messages sent to {label}.", _PRUNE)
PRUNE_SENT_SINGLE = register("cross.prune.sent.single", "Retired the history of 1 message sent to {label}.",
                             _PRUNE + _ONE_OF)
PRUNE_SENT_WAITING = register(
    "cross.prune.sent.waiting",
    "History of messages sent to {label} can be retired only after {label} prunes its side and either machine "
    "sends or asks the other again, which carries that back. Then run the same command again here.",
    "cross prune result; DRAFT-OPUS 2026-12-14 (Addendum B, at composition)")
_STUCK = "cross prune result at the pair's cap with no frontier back; DRAFT-OPUS 2026-12-14 (Addendum B, at composition)"
PRUNE_SENT_STUCK = register(
    "cross.prune.sent.stuck",
    "This machine's history with {label} is full, so it cannot send a new message. Nothing changed.", _STUCK + " (detail)")
PRUNE_SENT_STUCK_REMEDY = register(
    "cross.prune.sent.stuck.remedy",
    "Ask whoever uses {label} to prune there. Then run one of your earlier sends to {label} again: it still gets through, and it "
    "brings that back. Then run this command again. Only if {label} cannot be reached any more, unpair and pair again.",
    _STUCK + " (remedy)")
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
    peer = _peer(root)
    try:
        with peer.journal.named_archive(archive) as named:
            return _prune(peer, root, args.pair_id, named, archive, withdraw=getattr(args, "withdraw", False))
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


def _peer(root):
    from .cross_optin import open_peer

    return open_peer(root)


def _say(line):
    """Before the act, so what a person sees is a record of it whatever happens next. The result follows on stdout."""
    print(line, file=sys.stderr, flush=True)


def _open_sends(records, pair_id, direction):
    """`(open, lost)`: this side's messages without a receipt, and those that the receiver has already pruned past.

    The receiver prunes a message only when this side has confirmed its receipt. So a missing receipt below its frontier
    means that this folder was restored, and nothing can bring that receipt back.
    """
    own = [row for row in records if row.get("pair_id") == pair_id and row.get("direction") == direction]
    settled = {row["outbound_id"] for row in own if row["kind"] == "remote_peer_receipt"}
    frontier = max((row["frontier"] for row in own if row["kind"] == "remote_reconcile_frontier"), default=0)
    rows = sorted((row for row in own if row["kind"] == "remote_outbound" and row["id"] not in settled),
                  key=lambda row: row["delivery_seq"])
    return [row for row in rows if row["delivery_seq"] > frontier], [row for row in rows if row["delivery_seq"] <= frontier]


def _named(row):
    envelope = row["envelope"]
    return {"number": row["delivery_seq"], "key": row["idempotency_key"], "from": envelope["sender_node"],
            "to": envelope["recipient_node"], "time": envelope["sender_timestamp"], "kind": envelope["kind"]}


_NO_PROGRESS = 60  # Seconds without one settled number. An honest receiver takes one every two.


def _withdraw(peer, root, pair_id, rows, *, no_route, clock=monotonic, pause=sleep):
    """Ask the other machine to close each number, one connection for each. `(counts, the status that stopped it)`.

    Each number takes its own turn in this machine's line of sends, so other commands go on between two of them, and
    each result is whole before the next begins. The other machine takes one every two seconds after the first ten. A
    machine without a route offers each one to its listener until the other machine connects, as a reply does.
    """
    from contextlib import nullcontext
    from .cross_address import _LINE_KEEPS, _PROBE_SECONDS, SendLine, _offer
    from .cross_session import ReceiptStatus

    turn = 60 - _LINE_KEEPS
    counts, settled = Counter(), clock()
    for row in rows:
        while True:
            started = clock()
            try:
                with nullcontext() if no_route else SendLine(root, started + turn, clock=clock, pause=pause):
                    offer = _offer(peer, "withdraw", pair_id, until=clock() + (turn if no_route else _PROBE_SECONDS), clock=clock,
                                   pause=pause, repeat=no_route)
                    status = peer.withdraw(pair_id, row["id"], row["envelope"]["sender_node"], deadline=started + 60,
                                           hand_off=offer)
            except ProtocolRefusal as refusal:  # What was settled before it is still told.
                status = ReceiptStatus("UNKNOWN", row["id"], code=refusal.code)
            if (status.outcome, status.code) != ("transient_refused", "cross_rate_limited") or clock() - settled >= _NO_PROGRESS:
                break
            pause(2.0)
        if status.code == "cross_withdrawn":
            counts["withdrawn"] += 1
        elif status.outcome in ("delivered_remote", "refused_remote"):
            counts["arrived" if status.outcome == "delivered_remote" else "refused"] += 1
        elif status.code == "remote_envelope_conflict":  # Another message has this number there. The next one may be free.
            counts["used"] += 1
        else:
            return counts, status
        settled = clock()
    return counts, None


def _settle_open(peer, root, pair_id, direction, label, *, withdraw, no_route):
    """List what has no receipt, and with `withdraw` give all of it up. `(lines, evidence, complete)`"""
    from .cross_address import DIAL_PHRASES

    records = peer.journal.read_committed(require_settled=True).records
    rows, lost = _open_sends(records, pair_id, direction)
    lines, evidence, complete = [], {"messages": [_named(row) for row in rows]}, True
    if lost:
        lines.append(counted(OPEN_LOST, OPEN_LOST_SINGLE, len(lost), label=label))
        evidence["lost"] = [_named(row) for row in lost]
    if not rows:
        return lines, evidence if lost else None, True
    named = [counted(OPEN_SENDS_LINE, OPEN_SENDS_SINGLE, len(rows), label=label)]
    named += [OPEN_SEND.format(**{key: item[of] for key, of in (("time", "time"), ("node", "to"), ("key", "key"))})
              for item in evidence["messages"][:20]]
    if len(rows) > 20:
        named.append(OPEN_MORE.format(count=len(rows) - 20))
    if not withdraw:
        # FILE and not this run's own archive: by then it may exist, and an archive is never written twice.
        command = f"floati cross prune --root {_command_root(root)} --pair-id {pair_id} --archive FILE --withdraw"
        return lines + named + [OPEN_REMEDY.format(command=command, label=label)], evidence, True
    for line in named:
        _say(line)
    counts, stopped = _withdraw(peer, root, pair_id, rows, no_route=no_route)
    left = len(rows) - sum(counts.values())
    evidence.update({key: counts[key] for key in ("withdrawn", "arrived", "refused", "used")}, still_open=left)
    if stopped is not None:
        evidence["stopped"] = stopped.code
    nothing = stopped is not None and not counts and stopped.code in DIAL_PHRASES
    if nothing:
        lines.append(WITHDRAW_UNREACHED.format(label=label))
    for key, text, single in (("withdrawn", WITHDRAWN, WITHDRAWN_SINGLE), ("arrived", WITHDRAW_ARRIVED, WITHDRAW_ARRIVED),
                              ("refused", WITHDRAW_REFUSED, WITHDRAW_REFUSED), ("used", WITHDRAW_USED, WITHDRAW_USED_SINGLE)):
        if counts[key]:
            lines.append(counted(text, single, counts[key], label=label))
    if stopped is not None and stopped.code == "cross_transport_grant_unproved":
        lines.append(WITHDRAW_NO_ROUTE.format(label=label))
    elif left:
        lines.append(counted(WITHDRAW_LEFT, WITHDRAW_LEFT_SINGLE, left))
    if nothing:
        lines.append(WITHDRAW_NEVER.format(label=label, command=(
            f"floati cross unpair --root {_command_root(root)} --pair-id {pair_id}")))
    return lines, evidence, not left and not counts["used"]


def _finish_for_retired(peer, root, pair_id, direction, archive):
    """Finish the unread messages whose recipient was retired here, as far as this prune then reaches (R12 Am5.16)."""
    from .cross_authority import Capability
    from .cross_inbox import unfinished
    from .registry import Registry

    journal, nodes, registry = peer.journal, {}, Registry(root)
    records = journal.read_committed(require_settled=True).records
    waiting = [row for row in unfinished(records) if row.get("pair_id") == pair_id and row.get("direction") == direction]
    retired = {node: registry.with_retirement(node, lambda row: None if row is None else dict(row))
               for node in sorted({row["recipient"] for row in waiting})}
    waiting = [row for row in waiting if retired[row["recipient"]] is not None]
    reach = journal.receiver_reach(pair_id, direction, finished=frozenset(row["id"] for row in waiting)) if waiting else 0
    waiting = [row for row in waiting if row["delivery_seq"] <= reach]
    for row in waiting:
        nodes[row["recipient"]] = nodes.get(row["recipient"], 0) + 1
    for node, count in nodes.items():
        _say(counted(RETIRED_BEFORE, RETIRED_BEFORE_SINGLE, count, node=node, archive=archive))
    for row in waiting:
        result = journal.append(Capability("M", pair_id, verb="recipient_retired"),
                                retired_body(row, retired[row["recipient"]]))
        if result.status not in ("committed", "existing"):
            raise ProtocolRefusal(result.code or "cross_publication_pending", "a retired node's message is not finished yet")
    # Counted from the journal, so a prune that was cut after these rows is told in full by the next one.
    return [row for row in journal.read_committed(require_settled=True).records if row["kind"] == "remote_recipient_retired"
            and row["pair_id"] == pair_id and row["direction"] == direction]


def retired_body(row, retirement):
    from .cross_reserve import completion_id, delivery_key

    return {"kind": "remote_recipient_retired", "schema_version": 2,
            "id": completion_id(delivery_key(row["id"]), "remote_recipient_retired"), "inbound_id": row["id"],
            **{key: row[key] for key in ("enable_id", "enable_generation", "pair_id", "direction", "delivery_seq",
                                         "envelope_digest", "local_message_id", "recipient")},
            "retirement_id": retirement["id"], "retirement_sha256": sha256(encode_frame(retirement)).hexdigest()}


def _held_back(journal, pair_id, direction, outgoing, label, unproved):
    """Why the next received message cannot be retired, when a person can do something about it."""
    records = journal.read_committed(require_settled=True).records
    scoped = [row for row in records if row.get("pair_id") == pair_id and row.get("direction") == direction]
    frontier = max((row["frontier"] for row in scoped if row["kind"] == "cross_prune_checkpoint"), default=0)
    here = {row["delivery_seq"]: row for row in scoped if row["kind"] == "remote_inbound" and row["delivery_seq"] > frontier}
    missing = max(here, default=frontier) - frontier - len(here)
    lines, evidence = [], {}
    if missing:
        lines.append(counted(RECEIVED_MISSING, RECEIVED_MISSING_SINGLE, missing, label=label))
        evidence["missing"] = missing
    questions = {row["envelope_id"] for row in here.values()}
    for rows, text, field in zip(_open_sends(records, pair_id, outgoing), (RECEIVED_ANSWER, RECEIVED_ANSWER_LOST),
                                 ("open_answers", "lost_answers")):
        if any(row["envelope"].get("reply_to") in questions for row in rows):
            lines.append(text.format(label=label))
            evidence[field] = True
    if unproved:
        lines.append(counted(RECEIVED_REJECTION, RECEIVED_REJECTION_SINGLE, unproved, label=label))
        evidence["unproved_rejections"] = unproved
    return lines, evidence


def _prune(peer, root, pair_id, named, archive, *, withdraw=False):
    from .cross_authority import Capability
    from .cross_dial import receives_only

    journal = peer.journal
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
    told, open_sends, complete = _settle_open(peer, root, pair_id, outgoing, label, withdraw=withdraw,
                                             no_route=receives_only(activation))
    if open_sends is not None:
        evidence["open"] = open_sends
    prior = max((row["frontier"] for row in view.records if row["kind"] == "cross_prune_checkpoint"
                 and row.get("pair_id") == pair_id and row.get("direction") == incoming), default=0)
    received = [row for row in view.records if row["kind"] == "remote_inbound" and row.get("pair_id") == pair_id
                and row.get("direction") == incoming and row.get("delivery_seq", 0) > prior]
    if received:
        finished = _finish_for_retired(peer, root, pair_id, incoming, archive)
        result = journal.prune_receiver(capability, incoming, _NEVER, archive=named)
        retired = result["frontier"] - prior
        if result["state"] == "compacted" and retired > 0:
            lines.append(counted(PRUNE_RECEIVED, PRUNE_RECEIVED_SINGLE, retired, label=label, archive=archive))
            evidence.update(state="pruned", archive=str(archive))
        else:
            lines.append(PRUNE_RECEIVED_NONE.format(label=label))
        nodes = dict(Counter(row["recipient"] for row in finished if prior < row["delivery_seq"] <= result["frontier"]))
        lines += [counted(RETIRED_AFTER, RETIRED_AFTER_SINGLE, count, node=node, archive=archive)
                  for node, count in nodes.items()]
        held, why = _held_back(journal, pair_id, incoming, outgoing, label, result.get("unproved_rejections", 0))
        lines += held
        evidence["received"] = {"direction": incoming, "frontier": result["frontier"], "retired": max(retired, 0),
                                **({"retired_nodes": nodes} if nodes else {}), **why}
    floor, target, highest = journal.sender_retirable(pair_id, outgoing)
    if highest > floor:
        stuck = False
        if target > floor:
            journal.prune_sender(capability, outgoing, target, archive=named)
            lines.append(counted(PRUNE_SENT, PRUNE_SENT_SINGLE, target - floor, label=label))
            evidence.update(state="pruned", archive=str(archive))
        elif sender_capped(journal.read_committed(require_settled=True).records, pair_id, outgoing):
            stuck = True
            lines.extend([PRUNE_SENT_STUCK.format(label=label), PRUNE_SENT_STUCK_REMEDY.format(label=label)])
        else:
            lines.append(PRUNE_SENT_WAITING.format(label=label))
        evidence["sent"] = {"direction": outgoing, "floor": target, "retired": target - floor, "stuck": stuck}
    evidence["copy"] = lines + told
    return ("ok", evidence, 0) if complete else ("degraded", evidence, 35)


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
    from .cross_reserve import Budget, message_fits

    rows = [row for row in records if row["kind"] == "remote_outbound" and row.get("schema_version") == 2
            and row.get("pair_id") == pair and row.get("direction") == direction]
    if not rows:
        return False
    number = max(row["delivery_seq"] for row in rows) + 1
    cheapest = dict(rows[-1], idempotency_key="k", verb="ask", delivery_seq=number,
                    envelope_id=envelope_id(pair, direction, number))
    return not message_fits(project(records), cheapest, Budget(sender_replay_price(cheapest), 1))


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
USAGE_FULL = register("cross.status.usage.full", "This history is {pct}% full.",
                      "cross status warning for unavailable pairs; DRAFT-OPUS 2026-12-22")
USAGE_STOPPED = register("cross.status.usage.stopped", "{label} history is {pct}% full.",
                         "doctor warning after a recorded stop; DRAFT-OPUS 2026-12-22")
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
    warnings, _ = _history_warnings(root, now=now)
    return warnings


def _history_warnings(root, *, now):
    """Keep Doctor's warning template and published rows on the same committed view."""
    if not (root.tenant_home / "cross").is_dir():
        return [], USAGE_WARNING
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
    stopped = "disable_started" in outline(view.records).phases
    return warnings, USAGE_STOPPED if stopped else USAGE_WARNING
