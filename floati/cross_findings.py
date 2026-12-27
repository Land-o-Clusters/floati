"""A pin mismatch as a finding: a pure, read-only projection of the cross journal.

Design l.2887 ("Mismatch to needs"): the automatic `needs` write is dropped. `cross_pin_mismatch` is a data record,
written by class I (`remote_session_refused`) or by the class-L dialler (`remote_transport_attempt`), and `needs
show`, `status` and `doctor` project it. This module writes nothing: it reads the sealed journal from disk
(`CrossJournal.inspect_disk`, no anchor store, no lock created) and computes the finding when asked.
"""
from __future__ import annotations

from typing import Dict, List, Mapping, Optional, Sequence

from .copy import register
from .cross_journal import CrossJournal
from .cross_reserve import project
from .errors import IntegrityFailure, ProtocolRefusal

PIN_MISMATCH = "cross_pin_mismatch"
_SURFACE = "needs show, status and doctor: an active pair's pin mismatch; DRAFT-OPUS 2026-12-14"
# The architect's copy. Keys and their presenting sites are in the row's evidence doc.
_COUNT_SURFACE = "needs show, status and doctor: an active pair's pin mismatch; DRAFT-OPUS 2026-12-22"
DIAL = register("cross.pin_mismatch.dial", "When this machine connected to {label}, the machine that answered could "
                "not prove it is the one you paired with. Floati sent it nothing. "
                "The count for this kind of failure is at least {count}.",
                _COUNT_SURFACE + " (dial)")
LISTENER = register("cross.pin_mismatch.listener", "A machine connecting here as {label} could not prove it is the "
                    "one you paired with. Floati refused it. "
                    "The count for this kind of failure is at least {count}.", _COUNT_SURFACE + " (listener)")
REMEDY = register("cross.pin_mismatch.remedy", "Check {label} before you trust it again. If you cannot confirm it, "
                  "unpair it; floati cross status --root {root} shows its pair ID.", _SURFACE + " (remedy)")
UNKNOWN = register("cross.pin_mismatch.unknown", "Floati could not read this folder's cross-machine record, so it "
                   "cannot tell whether a paired machine failed to prove itself ({cause}).",
                   _SURFACE + " (unreadable journal)")


def _source(row: Mapping[str, object]) -> Optional[str]:
    if row.get("code") != PIN_MISMATCH:
        return None
    if row.get("kind") == "remote_transport_attempt" and row.get("schema_version") == 2 and row.get("outcome") == "UNKNOWN":
        return "dial"
    if row.get("kind") == "remote_session_refused":
        return "listener"
    return None


def _event(row: Mapping[str, object], source: str) -> Dict[str, object]:
    return {"record_id": row.get("id"), "seq": row.get("seq"), "source": source, "direction": row.get("direction")}


def pin_mismatches(records: Sequence[Mapping[str, object]]) -> List[Dict[str, object]]:
    """Each active pair's pin mismatches, in pair order: how many, the first and the latest. Pure."""
    active = project(records).active_pairs
    found: Dict[str, Dict[str, object]] = {}
    for row in records:
        source = _source(row)
        pair = row.get("pair_id")
        if source is None or not isinstance(pair, str) or pair not in active:
            continue
        entry = found.get(pair)
        if entry is None:
            label = active[pair].get("label")
            entry = found[pair] = {"pair_id": pair, "label": label if isinstance(label, str) else None,
                                   "count": 0, "sources": {"dial": 0, "listener": 0}, "first": _event(row, source)}
        entry["count"] += 1
        entry["sources"][source] += 1
        entry["latest"] = _event(row, source)
    return [found[pair] for pair in sorted(found)]


def _presented(item: Dict[str, object], root) -> Dict[str, object]:
    label = item["label"] or item["pair_id"]
    source = item["latest"]["source"]
    detail = DIAL if source == "dial" else LISTENER
    # Rewrites can drop earlier failures. Count surviving rows for the latest source only.
    return dict(item, detail=detail.format(label=label, count=item["sources"][source]),
                remedy=REMEDY.format(label=label, root=root.path))


def pin_mismatch_projection(root) -> Dict[str, object]:
    """`{state, items, cause}` for one root: `none` without a journal, `read`, or `unknown` with its cause."""
    try:
        view = CrossJournal.for_root(root).inspect_disk()
    except (IntegrityFailure, ProtocolRefusal) as exc:
        return {"state": "unknown", "items": [], "cause": exc.code}
    except OSError as exc:
        return {"state": "unknown", "items": [], "cause": type(exc).__name__}
    if view.journal_id is None:  # `inspect_disk` reports every view as disk_only; an absent journal has no id.
        return {"state": "none", "items": [], "cause": None}
    return {"state": "read", "items": [_presented(item, root) for item in pin_mismatches(view.records)],
            "cause": None}


def unknown_detail(cause: str) -> str:
    return UNKNOWN.format(cause=cause)
