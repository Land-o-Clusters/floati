"""Local stop evidence only. No admission, repair or store lookup."""
from __future__ import annotations

import os
import shlex
import stat
from contextlib import contextmanager

from .copy import register
from .cross_attended import verified_start
from .cross_anchor import Anchor
from .cross_coordinates import semantic, trust_coordinate
from .cross_journal import CHECKPOINT, LOCK, SEAL, CrossJournal, Storage, _ENABLE_ITEMS, _TEARDOWN_CHECKS
from .cross_keystore import ReadOutcome, decode_store_value, kept_marker
from .cross_records import priced_frame
from .cross_reserve import obligations, outline
from .errors import FloatiError


_SURFACE = "cross disable, status and board; DRAFT-OPUS 2026-12-22"
OFF = register("cross.off", "Cross-machine is off for this folder.", "cross status and disable; DRAFT-OPUS 2026-12-23")
_OFF = "cross status and disable, after a proved stop; DRAFT-OPUS 2026-12-23"
_GONE = register("cross.off.checked", "Floati checked that its connections, its background service and its keys for this "
                 "folder are gone.", _OFF)
_STAYS = register("cross.off.stays", "Your pairing history stays in this folder. One marker stays in your key store. "
                  "It is not a key.", _OFF)
_STAYS_ALONE = register("cross.off.stays.alone", "Your pairing history stays in this folder.",
                        "cross status and disable, after a proved stop and without the marker; DRAFT-OPUS 2026-12-24")
_MARKER = register("cross.off.marker", "It shows this folder used cross-machine, so a restored copy cannot pass as new. "
                   "Remove it only if you will never turn cross-machine on again in this folder.", _OFF)
_NOT_TOLD = register("cross.off.others", "Other machines were not told. If one of them still lists this machine, "
                     "unpair it there too.", _OFF)
_WAS_OFF = register("cross.stop.board.off", "Cross-machine was turned off for this folder.", "board; DRAFT-OPUS 2026-12-23")
_CHECK_OFF = register("cross.stop.board.check", "To check that it is still off, run", "board; DRAFT-OPUS 2026-12-23")
_BOARD = register("cross.stop.board", "The board does not read the key store. To see whether cross-machine is on, run",
                  "board; DRAFT-OPUS 2026-12-23")
FOLDER_UNREADABLE = register("cross.folder.unreadable", "Floati could not read the cross-machine folder. Messages from "
                             "other machines may be waiting.", "doctor and board; DRAFT-OPUS 2026-12-24")
_SEE_STATE = register("cross.folder.unreadable.next", "To see its state, run", "board; DRAFT-OPUS 2026-12-24")
_CURRENT = register("cross.stop.current", "Cross-machine stop for {root}. Time unknown.", _SURFACE)
_EARLIER = register("cross.stop.earlier", "Earlier stop for {root}. Time unknown.", _SURFACE)
_SCOPE = register("cross.stop.scope", "Local record for enable {enable}, generation {generation}.", _SURFACE)
UNCONFIRMED = register("cross.stop.unconfirmed", "Floati could not confirm the stop.", _SURFACE)
_UNKNOWN = register("cross.stop.unknown", "Floati could not verify the current state.", _SURFACE)
_UNFINISHED = register("cross.stop.unfinished", "Floati recorded the stop. Removal is unfinished.", _SURFACE)
_STEP = register("cross.stop.step", "Next step — {step}.", _SURFACE)
_INVENTORY = register("cross.stop.inventory", "Floati could not confirm which items remain.", _SURFACE)
_LEFT = register("cross.stop.remaining", "{count} items still to verify — {items}.", _SURFACE)
_ONE = register("cross.stop.one", "1 item still to verify — {items}.", _SURFACE)
_NONE = register("cross.stop.none", "All inventoried items passed the removal check.", _SURFACE)
_PASSED = register("cross.stop.passed", "{check} passed", _SURFACE)
_FAILED = register("cross.stop.failed", "{check} failed", _SURFACE)
_CHECKS = register("cross.stop.checks", "At measurement — {checks}.", _SURFACE)
_DENIED = register("cross.stop.denied", "The key store confirmed the anchor was absent.", _SURFACE)
_UNPROVED = register("cross.stop.unproved", "Floati could not confirm that other machines are refused.", _SURFACE)
_MEASURED = register("cross.stop.measured", "Floati verified removal when it finished the stop. "
                     "The pairing history and one marker remain.", _SURFACE)
_MEASURED_ALONE = register("cross.stop.measured.alone", "Floati verified removal when it finished the stop. "
                           "The pairing history remains.", "cross disable and status, without the marker; DRAFT-OPUS 2026-12-24")
_NOTICE = register("cross.stop.notice", "Other machines were not notified. If any of them still list a pairing "
                   "with this machine, unpair it there too.", _SURFACE)
_NOTICE_UNKNOWN = register("cross.stop.notice_unknown", "Floati could not confirm whether the other machines "
                           "were notified.", _SURFACE)
_STALE = register("cross.stop.stale", "This record describes an earlier stop.", _SURFACE)
_RETRY = register("cross.stop.retry", "Check that this is the current folder and the same enable before you retry.", _SURFACE)
PLAIN = register("cross.stop.plain", "For the full record, run the same board command with --no-animation.", _SURFACE)
COMPACT = register("cross.stop.compact", "State unknown. Run the same board command with --no-animation.", _SURFACE)
SHORT = register("cross.stop.short", "Run board again with --no-animation.", _SURFACE)


def status_argv(root):
    return ["floati", "cross", "status", "--root", str(root.tenant_home)]


def disable_argv(root):
    return ["floati", "cross", "disable", "--root", str(root.tenant_home)]


def _measurement(receipt, scope):
    # Reuse the closed receipt schema, including all four checks, unique sorted
    # absence observations, exact receipt ID and causes. No new record is made.
    priced_frame(semantic(receipt), receipt["seq"], receipt["prev"])
    required = {"anchor", "store-intents", *_ENABLE_ITEMS}
    required.update("pair:" + row["pair_id"] for row in scope if row["kind"] == "cross_pair_active")
    return required.issubset(item["item"] for item in receipt["items"])


def _checks(checks):
    measured = [(_PASSED if checks[key] else _FAILED).format(check=key)
                for key in sorted(_TEARDOWN_CHECKS) if checks.get(key) is not None]
    return [_CHECKS.format(checks=", ".join(measured))] if measured else []


def _remaining(inventory):
    if inventory is None:
        return _INVENTORY
    # Unproved items are work left to verify. A failed read cannot count
    # physical objects. In particular, never print a quota migration token.
    names = [name.split(":", 1)[0] for name, item in sorted(inventory.items())
             if item["class"] != "confirmed_absent"]
    if not names:
        return _NONE
    return (_ONE if len(names) == 1 else _LEFT).format(count=len(names), items=", ".join(names))


def _observation_conflict(records, generation, observed, progress):
    # Fixture anchors are objects. A platform observation carries the closed
    # store codec. Never open the slot again or expose its contents.
    removed = (progress.inventory or {}).get("anchor", {}).get("class") == "confirmed_absent"
    if observed.outcome is ReadOutcome.CONFIRMED_ABSENT:
        return [] if removed else [_UNKNOWN]
    if observed.outcome is not ReadOutcome.PRESENT:
        return [_UNKNOWN]
    value = observed.value
    anchor = decode_store_value(value) if isinstance(value, bytes) else value
    if not isinstance(anchor, Anchor):
        return [_UNKNOWN]
    trust = trust_coordinate(records)
    if trust and anchor.trust[:2] != trust[:2]:
        return [_STALE, _UNKNOWN]
    if removed or anchor.generation != generation or anchor.trust != trust:
        return [_UNKNOWN]
    return []


def disable_advice(root, view, start, result, progress, observed, *, off=False, marker=True):
    """Expose an argv only for the exact conditional retry shown to the caller."""
    advice = {}
    try:
        lines = _describe(root, view.records, attempt=start, result=result, progress=progress,
                          observed=observed, journal_generation=view.generation, advice=advice, off=off,
                          marker=marker)
    except (FloatiError, KeyError, TypeError, ValueError):
        return {"stop": [UNCONFIRMED]}
    return dict(advice, stop=lines)


def marker_gone(store, root):
    """Whether the kept marker is known to be gone. A store that cannot be read says nothing about it."""
    try:
        return store.read(root) == "never_established"
    except (FloatiError, OSError):
        return False


def off_lines(records, pairs_ended, *, marker=True):
    """What a person needs to know after a stop that `CrossJournal.read_off` proved for these records."""
    receipt = next((row for row in reversed(records) if row["kind"] == "cross_teardown_receipt"), {})
    checks = receipt.get("checks", {})
    return [*([_GONE] if all(checks.get(key) is True for key in _TEARDOWN_CHECKS) else []), *([_STAYS, _MARKER] if marker else [_STAYS_ALONE]),
            *([_NOT_TOLD] if pairs_ended else [])]


def stop_lines(root, records, *, uncertain=True, allow_retry=True, off=False, board=False, marker=True):
    """Describe the latest sealed stop. Only disable supplies live observations.

    `off`: the caller has `CrossJournal.read_off`'s proof for these records. `board`: it never looks at the store.
    `marker`: False when the caller saw that the kept marker is gone.
    """
    try:
        return _describe(root, records, uncertain=uncertain, advice={} if allow_retry else None, off=off, board=board,
                         marker=marker)
    except (FloatiError, KeyError, TypeError, ValueError):
        return [_UNKNOWN]


def _describe(root, records, *, advice, uncertain=True, attempt=None, result=None,
              progress=None, observed=None, journal_generation=None, off=False, board=False, marker=True):
    ask = [_BOARD, shlex.join(status_argv(root))] if board else [_UNKNOWN]
    starts = [i for i, row in enumerate(records) if row.get("phase") == "enable_started"]
    index = next((i for i in reversed(range(len(records))) if records[i].get("phase") == "disable_started"), None)
    if index is None:
        if attempt is not None:
            return [UNCONFIRMED]
        return ask if uncertain and starts else []
    begin = max(i for i in starts if i < index)
    end = next((i for i in starts if i > index), len(records))
    earlier = end < len(records)
    start = verified_start(semantic(records[begin]))
    home = str(root.tenant_home)
    if attempt is not None and (earlier or start != attempt):
        return [UNCONFIRMED, _STALE]
    if start["plan"]["root"] != home or not home.isprintable():
        return [_UNKNOWN]
    enable, generation = start["enable_id"], start["enable_generation"]
    scope = records[begin:end]
    relevant = [row for row in scope if row.get("phase") in ("disable_started", "disable_complete")
                or row["kind"] == "cross_teardown_receipt"]
    if (relevant[0]["kind"] != "cross_optin" or relevant[0].get("phase") != "disable_started"
        or relevant[0].get("schema_version") != 1
        or any((row.get("enable_id"), row.get("enable_generation")) != (enable, generation) for row in relevant)):
        return [_UNKNOWN]
    lines = [(_EARLIER if earlier else _CURRENT).format(root=shlex.quote(home)),
             _SCOPE.format(enable=enable, generation=generation)]
    # Teardown releases exclusion before the presentation read. A concurrent
    # closer can have advanced even this same enable. Do not combine its rows
    # with the interrupted caller's inventory, checks or retry.
    plan = obligations(outline(scope))
    if result is not None:
        if (plan[0][0] if plan else None) != result.get("step"):
            return lines + [_UNKNOWN]
        if plan or observed.outcome is not ReadOutcome.CONFIRMED_ABSENT:
            conflict = _observation_conflict(records, journal_generation, observed, progress)
            if conflict:
                return lines + conflict
    receipt = relevant[1] if len(relevant) > 1 and relevant[1]["kind"] == "cross_teardown_receipt" else None
    if receipt is not None and not _measurement(receipt, scope):
        return lines + [_UNKNOWN]
    live = progress is not None and progress.inventory is not None
    complete = (len(relevant) == 3 and receipt is not None and relevant[2]["kind"] == "cross_optin"
                and relevant[2].get("phase") == "disable_complete" and relevant[2].get("schema_version") == 1)
    # Replay observes the anchor again, but does not repeat the inventory.
    measured = live and progress.inventory.get("anchor", {}).get("class") == "confirmed_absent"
    replay = complete and not live and result is not None and result["state"] == "complete"
    denied = off or (measured or replay) and observed.outcome is ReadOutcome.CONFIRMED_ABSENT
    if board and complete and not earlier:
        return [_WAS_OFF, _CHECK_OFF, shlex.join(status_argv(root))]
    if earlier:
        lines.append(_STALE)
    if board and complete:  # An unfinished stop names its own next step below.
        lines.extend(ask)
    else:
        lines.append(_DENIED if denied else _UNPROVED)
        if not denied or replay and not off:
            lines.append(_UNKNOWN)
    if complete:
        kept = kept_marker(root, start["plan"]["store"])
        lines.extend([*([_MEASURED, kept["copy"], kept["why"]] if marker else [_MEASURED_ALONE]), *_checks(receipt["checks"])])
    elif not earlier and plan and len(relevant) == 1 + int(receipt is not None):
        step = plan[0][0].split(":", 1)[0]
        lines.extend([_UNFINISHED, _STEP.format(step=step), _remaining(progress.inventory if live else None)])
        if live:
            lines.extend(_checks(progress.checks))
        elif receipt is not None:
            lines.extend(_checks(receipt["checks"]))
        if advice is not None:
            advice["retry"] = disable_argv(root)
            lines.extend([_RETRY, shlex.join(advice["retry"])])
    else:
        return lines + [_UNKNOWN]
    # A replay did not perform the original removal. Never tell a later
    # generation to unpair on the strength of the old record.
    notices = receipt["notices"] if receipt is not None else ()
    paired = notices or any(row["kind"] == "cross_pair_active" for row in scope)
    if not earlier and not any(item["outcome"] == "notified" for item in notices):
        this_call = result is not None and (live or (plan and receipt is None))
        lines.append(_NOTICE if off or this_call or not paired else _NOTICE_UNKNOWN)
    return lines


@contextmanager
def _regular(path):
    # The advisory lock deadline starts after open. Never wait for a FIFO
    # writer on the board, even if the entry changed since discovery.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError
        yield handle


class _BoardStorage(Storage):
    def read(self, name):
        with _regular(self._path(name)) as handle:
            return handle.read(min(os.fstat(handle.fileno()).st_size, 64 * 1024 * 1024))


class _BoardJournal(CrossJournal):
    """Use the same bounded shared lock and seal verifier with read-only regular descriptors."""

    @contextmanager
    def _read_lock(self):
        path = self.directory / LOCK
        with _regular(path) as handle, self._lock(exclusive=False, _open_handle=lambda: handle):
            if not os.path.samestat(os.fstat(handle.fileno()), path.lstat()):
                raise OSError
            yield "locked"

    def _marked_prefix(self, name, key, data, length):
        return None  # Skip the optional on-disk acceleration file and verify in full.


def _board_view(root):
    """The sealed local history, or None where this folder never had one. Raises when it is there and cannot be read."""
    directory = root.tenant_home / "cross"
    try:
        mode = os.lstat(directory).st_mode
    except FileNotFoundError:
        return None  # Only a missing folder is an unused one. Any other error says nothing about it.
    if not stat.S_ISDIR(mode):
        raise OSError("the cross-machine folder is not a folder")
    if not {CHECKPOINT, SEAL} & set(os.listdir(directory)):
        return None  # It never published, so there is nothing to miss. The inbox reads it the same way.
    return _BoardJournal.for_root(root, storage=_BoardStorage(directory)).inspect_disk()


def board_stop(root):
    try:
        view = _board_view(root)
        if view is None:
            return ()
        return tuple(stop_lines(root, view.records, board=True)) if view.journal_id else (
            _BOARD, shlex.join(status_argv(root)))
    except (FloatiError, OSError, ValueError):
        return (FOLDER_UNREADABLE, _SEE_STATE, shlex.join(status_argv(root)))
