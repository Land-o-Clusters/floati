"""Pure viewport model and renderer for the Floati harbor board."""

from __future__ import annotations

from textwrap import wrap

import json
import re
from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Sequence

from .copy import register
from .errors import SnapshotRefusal
from .tui_activity import activity_braille


BUOY_ORANGE = "\x1b[38;5;208m"
BUOY_ORANGE_16 = "\x1b[93m"
STRUCTURE_INK = "\x1b[38;5;240m"
BODY_INK = "\x1b[38;5;252m"
DIM_INK = "\x1b[38;5;245m"
WATERLINE_INK = "\x1b[38;5;37m"
WARNING_AMBER = "\x1b[38;5;214m"
VIOLATION_RED = "\x1b[38;5;196m"
ACTIVITY_CYAN = "\x1b[38;5;45m"
HEALTH_GREEN = "\x1b[38;5;42m"
RESET = "\x1b[0m"

_PALETTE_16 = {
    "brand": BUOY_ORANGE_16,
    "structure": "\x1b[90m",
    "body": "\x1b[97m",
    "dim": "\x1b[37m",
    "waterline": "\x1b[36m",
    "warning": "\x1b[33m",
    "violation": "\x1b[31m",
    "activity": "\x1b[96m",
    "healthy": "\x1b[32m",
}
_PALETTE_256 = {
    "brand": BUOY_ORANGE,
    "structure": STRUCTURE_INK,
    "body": BODY_INK,
    "dim": DIM_INK,
    "waterline": WATERLINE_INK,
    "warning": WARNING_AMBER,
    "violation": VIOLATION_RED,
    "activity": ACTIVITY_CYAN,
    "healthy": HEALTH_GREEN,
}
_RED_WORKER_OUTCOMES = frozenset(
    {
        "process_died",
        "process_start_failed",
        "adapter_error",
        "adapter_malformed_output",
        "credential_network_boundary_unruled",
    }
)
_RECEIPT_ID = re.compile(r"(?:worker-receipt|worker-refusal)-[a-zA-Z0-9-]+")
_VISIBLE_INBOX_COUNT = re.compile(r"(?<!\d)([1-9]\d*)(?=\s{2}\d{2}:\d{2}:\d{2})")

HEADER = register("tui.header", "FLOATI // HARBOR BOARD", "TUI header")
PLAIN_PREFIX = register("tui.plain_prefix", "PLAIN DUMP", "TUI degraded mode")
NODE_COLUMN = register("tui.node_column", "NODE", "TUI node table")
NODE_COLUMN_TAIL = register("tui.node_column_tail", "LIVE       AUTH       MUTEX      INBOX  LAST", "TUI node table")
OLDER_DENIALS_SUFFIX = register("tui.denial_older", "older denials · floati log to list", "TUI refusal alert")
WORK_HEADER = register("tui.work_header", "WORK DAG", "TUI work panel")
RECEIPTS_HEADER = register("tui.receipts_header", "RECEIPTS", "TUI receipts ticker")
DENIAL_LABEL = register("tui.denial", "! DENIAL", "TUI refusal alert")
UNPRESENTED_LABEL = register("tui.unpresented", "UNPRESENTED", "TUI unpresented delivery flag")
HINT_BAR = register("tui.hints", "↑/k ↓/j select  enter detail  a ack  q quit", "TUI hint bar")
OBSERVED_LABEL = register("tui.observed", "OBSERVED", "TUI observation label")
STALE_LABEL = register("tui.stale", "! STALE", "TUI stale lease alert")
NO_NODES_LABEL = register("tui.no_nodes", "NO NODES", "TUI empty node state")
NONE_LABEL = register("tui.none", "NONE", "TUI empty value")
DELIVERY_LABEL = register("tui.delivery", "DELIVERY", "TUI delivery receipt label")
ACK_LABEL = register("tui.ack", "ACK", "TUI acknowledgment receipt label")
MESSAGE_PROGRESS_LABEL = register("tui.message_progress", "DELIVERED / ACKNOWLEDGED / CONSUMED", "TUI explicit message receipt progress")
MESSAGE_PROGRESS_SHORT = register("tui.message_progress_short", "D/A/C", "TUI message receipt progress columns")
ITEM_LABEL = register("tui.item", "ITEM", "TUI singular receipt item")
ITEMS_LABEL = register("tui.items", "ITEMS", "TUI plural receipt items")
HOLDER_LABEL = register("tui.holder", "holder:", "TUI work holder label")
DETAIL_LABEL = register("tui.detail", "DETAIL", "TUI selected node detail")
ROLE_LABEL = register("tui.role", "ROLE", "TUI node role label")
VISIBLE_MAIL_LABEL = register("tui.visible_mail", "VISIBLE MAIL", "TUI visible mail label")
PENDING_AT_PAUSE_LABEL = register("tui.pending_at_pause", "PENDING-AT-PAUSE", "TUI non-waking mail label")
UNKNOWN_LABEL = register("tui.unknown", "UNKNOWN", "TUI unknown value")
ROSTER_OWNER = register("tui.roster.owner", "OWNER", "TUI roster; DRAFT")
ROSTER_HARNESS = register("tui.roster.harness", "HARNESS", "TUI roster; DRAFT")
ROSTER_REPOSITORY = register("tui.roster.repository", "REPOSITORY", "TUI roster; DRAFT")
ROSTER_ACTIVITY = register("tui.roster.activity", "ACTIVITY", "TUI roster; DRAFT")
ROSTER_ACTION = register("tui.roster.action", "ACTION", "TUI roster; DRAFT")
ROSTER_LIVENESS = register("tui.roster.liveness", "LIVENESS", "TUI roster; DRAFT")
ROSTER_MEASURED = register("tui.roster.measured", "MEASURED", "TUI roster; DRAFT")
ROSTER_UNKNOWN = register("tui.roster.unknown", "UNKNOWN", "TUI roster; DRAFT")
ROSTER_AGE = register("tui.roster.age", "age", "TUI roster; DRAFT")
ROSTER_REPORTED = register("tui.roster.reported", "reported", "TUI roster; DRAFT")
ROSTER_NO_REPORT = register(
    "tui.roster.no_report_since", "no report since", "TUI roster"
)
VIOLATION_PREFIX = register("tui.violation_prefix", "x ", "TUI violation fallback prefix")
LIVE_MAP_HEADER = register(
    "tui.live_map.header",
    "FLOATI // LIVE HARBOR MAP",
    "Live Harbor Map header",
)
LIVE_MAP_ESTATE = register(
    "tui.live_map.estate", "ESTATE", "Live Harbor Map summary"
)
LIVE_MAP_PIER = register(
    "tui.live_map.pier", "PIER", "Live Harbor Map pier label"
)
LIVE_MAP_VESSEL = register(
    "tui.live_map.vessel", "VESSEL", "Live Harbor Map vessel label"
)
LIVE_MAP_CHANNELS = register(
    "tui.live_map.channels", "CHANNELS", "Live Harbor Map channel panel"
)
LIVE_MAP_ENVELOPE = register(
    "tui.live_map.envelope", "ENVELOPE", "Live Harbor Map envelope pulse"
)
LIVE_MAP_LEDGER = register(
    "tui.live_map.ledger", "LEDGER EVENTS", "Live Harbor Map ledger count"
)
LIVE_MAP_LAST = register(
    "tui.live_map.last", "LAST", "Live Harbor Map activity age"
)
LIVE_MAP_HINTS = register(
    "tui.live_map.hints",
    "↑/k ↓/j select  enter detail  q quit",
    "Live Harbor Map hint bar",
)
WORKERS_HEADER = register("tui.workers_header", "WORKERS", "TUI worker panel")
CONSUMPTION_HEADER = register("tui.consumption_header", "CONSUMPTION", "TUI consumption panel")
COORDINATE_LABEL = register("tui.coordinate", "coordinate:", "TUI consumption coordinate")
UNSATISFIED_WAKE_LABEL = register("tui.unsatisfied_wake", "UNSATISFIED WAKE", "TUI consumption warning")
WORKER_CLAIM = register("tui.worker_claim", "CLAIM", "TUI worker claim state")
WORKER_DRIVING = register("tui.worker_driving", "DRIVING", "TUI worker driving state")
WORKER_DEGRADED = register("tui.worker_degraded", "DEGRADED", "TUI worker degraded state")
WORKER_COMPLETE = register("tui.worker_complete", "COMPLETE", "TUI worker complete state")
WORKER_PROCESS_DIED = register("tui.worker_process_died", "PROCESS DIED", "TUI worker process death")
WORKER_PROCESS_TIMEOUT = register("tui.worker_process_timeout", "PROCESS TIMEOUT", "TUI worker timeout")
WORKER_PROCESS_START_FAILED = register("tui.worker_process_start_failed", "PROCESS START FAILED", "TUI worker process start failure")
WORKER_ADAPTER_ERROR = register("tui.worker_adapter_error", "ADAPTER ERROR", "TUI worker adapter error")
WORKER_ADAPTER_MALFORMED = register("tui.worker_adapter_malformed", "MALFORMED OUTPUT", "TUI worker malformed output")
WORKER_BOUNDARY_UNRULED = register("tui.worker_boundary_unruled", "BOUNDARY UNDECIDED", "TUI worker boundary refusal")
WORK_READY = register("tui.work_ready", "READY", "TUI work readiness")
WORK_BLOCKED = register("tui.work_blocked", "BLOCKED", "TUI work readiness")
WORK_CLAIMED = register("tui.work_claimed", "CLAIMED", "TUI work readiness")
WORK_DONE = register("tui.work_done", "DONE", "TUI work readiness")
NEEDS_LABEL = register("tui.needs", "needs:", "TUI dependency edge label")
WORKER_RECEIPT_LABEL = register("tui.worker_receipt", "WORKER", "TUI worker receipt label")
WORKER_PROCESS_CANCELLED = register("tui.worker_process_cancelled", "PROCESS CANCELLED", "TUI worker cancellation")
WORKER_AUTHORITY_CHANGED = register("tui.worker_authority_changed", "AUTHORITY CHANGED", "TUI worker authority expiry")
WORKER_AUTHORITY_EXPIRED = register("tui.worker_authority_expired", "AUTHORITY EXPIRED", "TUI worker authority expiry")
EFFECTS_HEADER = register("tui.effects_header", "EFFECTS", "TUI effect status")
EFFECT_CONFIRMED_LABEL = register("tui.effect_confirmed", "confirmed:", "TUI effect status")
EFFECT_COMPENSATION_LABEL = register("tui.effect_compensation", "compensation:", "TUI effect status")
EFFECT_PROPOSED_LABEL = register("tui.effect_proposed", "proposed:", "TUI effect status")
EFFECT_EXECUTED_LABEL = register("tui.effect_executed", "executed:", "TUI effect status")
EFFECT_UNKNOWN_ALERT = register("tui.effect_unknown", "!! EFFECT UNKNOWN", "TUI effect alert")
EFFECT_INCOMPLETE_ALERT = register("tui.effect_incomplete", "!! EFFECT INCOMPLETE", "TUI effect alert")
EFFECT_FAILED_ALERT = register("tui.effect_failed", "! EFFECT FAILED", "TUI effect alert")
DISK_WATCH_ALERT = register(
    "tui.disk_watch_below",
    "! HOST DISK BELOW FLEET FLOOR",
    "TUI host disk alert",
)
DISK_WATCH_UNMEASURED_ALERT = register(
    "tui.disk_watch_unmeasured",
    "! HOST DISK CANNOT BE MEASURED",
    "TUI host disk alert",
)
DISK_WATCH_PARTIAL_ALERT = register(
    "tui.disk_watch_partial",
    "! HOST DISK PARTIAL: {free} free, build size not fully measured",
    "TUI host disk alert; DRAFT-OPUS 2026-10-25",
)
DISK_WATCH_ONE_CAPPED_TREE = register(
    "tui.disk_watch_one_capped_tree",
    " (1 folder too large to count)",
    "TUI host disk alert suffix; DRAFT-OPUS 2026-10-25",
)
DISK_WATCH_CAPPED_TREES = register(
    "tui.disk_watch_capped_trees",
    " ({count} folders too large to count)",
    "TUI host disk alert suffix; DRAFT-OPUS 2026-10-25",
)
TIDE_LABEL = register("tui.tide", "TIDE", "TUI tide turnover state")
APPROVAL_HEADER = register(
    "tui.approval.header",
    "APPROVAL REQUIRED",
    "Interactive approval panel header",
)
APPROVAL_RECORD = register(
    "tui.approval.record",
    "EXACT RECORD UNDER DECISION",
    "Interactive approval panel record label",
)
APPROVAL_HINTS = register(
    "tui.approval.hints",
    "Esc refuse · digits/arrows move · Enter commit",
    "Interactive approval panel hint bar",
)


@dataclass(frozen=True)
class HarborBoardModel:
    observed_at: str
    nodes: Sequence[Mapping[str, object]]
    work_items: Sequence[Mapping[str, object]]
    deliveries: Sequence[Mapping[str, object]]
    acknowledgments: Sequence[Mapping[str, object]]
    denials: Sequence[Mapping[str, object]]
    stale_leases: Sequence[Mapping[str, object]]
    workers: Sequence[Mapping[str, object]] = ()
    consumption: Mapping[str, object] = field(default_factory=dict)
    worker_refusals: Sequence[Mapping[str, object]] = ()
    worker_receipts: Sequence[Mapping[str, object]] = ()
    effects: Mapping[str, object] = field(default_factory=dict)
    adhoc_threads: Mapping[str, object] = field(default_factory=dict)
    fleet_presence: str = ""
    cross_stop: tuple[str, ...] = ()

    @classmethod
    def from_projection(
        cls,
        snapshot: Mapping[str, object],
        work_items: Sequence[Mapping[str, object]],
        receipts: Mapping[str, Sequence[Mapping[str, object]]],
    ) -> "HarborBoardModel":
        nodes = tuple(dict(node) for node in snapshot.get("nodes", []))
        deliveries = tuple(dict(item) for item in receipts.get("deliveries", []))
        # BUS-DELIVERY-UNPRESENTED-1: the seat board counts each node's
        # delivered_unpresented receipts; the frozen status contract's node
        # shape stays closed, so the count lives on the board only.
        unpresented: Dict[str, int] = {}
        for row in deliveries:
            if row.get("kind") == "delivered_unpresented":
                recipient = str(row.get("recipient", ""))
                unpresented[recipient] = unpresented.get(recipient, 0) + 1
        for node in nodes:
            node_id = str(node.get("node_id", ""))
            if node_id in unpresented:
                node["delivered_unpresented"] = unpresented[node_id]
        return cls(
            observed_at=str(snapshot.get("observed_at", "unknown")),
            nodes=nodes,
            work_items=tuple(dict(item) for item in work_items),
            deliveries=deliveries,
            acknowledgments=tuple(dict(item) for item in receipts.get("acks", [])),
            denials=tuple(dict(item) for item in receipts.get("denials", [])),
            stale_leases=tuple(dict(item) for item in snapshot.get("stale_leases", [])),
            workers=tuple(dict(item) for item in snapshot.get("workers", [])),
            consumption=dict(snapshot.get("consumption", {})),
            worker_refusals=tuple(
                dict(item) for item in snapshot.get("worker_refusals", [])
            ),
            worker_receipts=tuple(dict(item) for item in receipts.get("workers", [])),
            effects=dict(snapshot.get("effects", {})),
            adhoc_threads=dict(snapshot.get("adhoc_threads", {})),
        )

    def to_snapshot(self) -> Dict[str, object]:
        snapshot = {
            "observed_at": self.observed_at,
            "nodes": [dict(item) for item in self.nodes],
            "work_items": [dict(item) for item in self.work_items],
            "deliveries": [dict(item) for item in self.deliveries],
            "acknowledgments": [dict(item) for item in self.acknowledgments],
            "denials": [dict(item) for item in self.denials],
            "stale_leases": [dict(item) for item in self.stale_leases],
            "workers": [dict(item) for item in self.workers],
            "consumption": dict(self.consumption),
            "worker_refusals": [dict(item) for item in self.worker_refusals],
            "worker_receipts": [dict(item) for item in self.worker_receipts],
            "effects": dict(self.effects),
        }
        if self.adhoc_threads:
            snapshot["adhoc_threads"] = dict(self.adhoc_threads)
        return snapshot

    @classmethod
    def from_snapshot(cls, payload: Mapping[str, object]) -> "HarborBoardModel":
        sequence_fields = {
            "nodes",
            "work_items",
            "deliveries",
            "acknowledgments",
            "denials",
            "stale_leases",
            "workers",
            "worker_refusals",
            "worker_receipts",
        }
        base_fields = sequence_fields | {"observed_at", "consumption", "effects"}
        if set(payload) not in (base_fields, base_fields | {"adhoc_threads"}):
            raise SnapshotRefusal(
                "snapshot_payload_invalid", "board model fields are invalid"
            )
        if not isinstance(payload["observed_at"], str) or not isinstance(
            payload["consumption"], dict
        ) or not isinstance(
            payload["effects"], dict
        ):
            raise SnapshotRefusal(
                "snapshot_payload_invalid", "board model scalar fields are invalid"
            )
        if payload["effects"] and "attention" not in payload["effects"]:
            raise SnapshotRefusal(
                "snapshot_payload_invalid",
                "board model scalar fields are invalid",
            )
        for field_name in sequence_fields:
            value = payload[field_name]
            if not isinstance(value, list) or not all(
                isinstance(item, dict) for item in value
            ):
                raise SnapshotRefusal(
                    "snapshot_payload_invalid",
                    f"board model {field_name} rows are invalid",
                )
        return cls(
            observed_at=str(payload["observed_at"]),
            nodes=tuple(dict(item) for item in payload["nodes"]),
            work_items=tuple(dict(item) for item in payload["work_items"]),
            deliveries=tuple(dict(item) for item in payload["deliveries"]),
            acknowledgments=tuple(
                dict(item) for item in payload["acknowledgments"]
            ),
            denials=tuple(dict(item) for item in payload["denials"]),
            stale_leases=tuple(dict(item) for item in payload["stale_leases"]),
            workers=tuple(dict(item) for item in payload["workers"]),
            consumption=dict(payload["consumption"]),
            worker_refusals=tuple(
                dict(item) for item in payload["worker_refusals"]
            ),
            worker_receipts=tuple(
                dict(item) for item in payload["worker_receipts"]
            ),
            effects=dict(payload["effects"]),
            adhoc_threads=dict(payload.get("adhoc_threads", {})),
        )


def honest_percent(value: float) -> int:
    return round(max(0.0, min(1.0, float(value))) * 100)


def settle_geometry(target: float, progress: float) -> float:
    """Two-segment settle phrase: geometry may overshoot; testimony never does."""

    destination = max(0.0, min(1.0, float(target)))
    phase = max(0.0, min(1.0, float(progress)))
    peak = min(1.0, destination * 1.06)
    if phase <= 0.70:
        normalized = phase / 0.70
        eased = 1 - (1 - normalized) ** 3
        return peak * eased
    normalized = (phase - 0.70) / 0.30
    eased = normalized * normalized * (3 - 2 * normalized)
    return peak + (destination - peak) * eased


def _clip(value: str, width: int) -> str:
    if width <= 0:
        return ""
    if len(value) <= width:
        return value
    if width == 1:
        return "…"
    return value[: width - 1] + "…"


def _short_work_id(value: object) -> str:
    identifier = str(value)
    if len(identifier) <= 18:
        return identifier
    prefix = identifier.split("-", 1)[0] + "-" if "-" in identifier else ""
    return prefix + "…" + identifier[-6:]


def _node_width(model: HarborBoardModel) -> int:
    return max([18, *(len(str(node.get("node_id", UNKNOWN_LABEL))) for node in model.nodes)])


def _node_columns(node_width: int, width: int) -> str:
    return _clip(f"{NODE_COLUMN:<{node_width}} {NODE_COLUMN_TAIL}", width)


def _roster_lines(node: Mapping[str, object], width: int) -> List[str]:
    roster = node.get("roster")
    if not isinstance(roster, Mapping):
        return []
    labels = (
        ("owner", ROSTER_OWNER),
        ("harness", ROSTER_HARNESS),
        ("repository_branch", ROSTER_REPOSITORY),
        ("activity", ROSTER_ACTIVITY),
        ("current_action", ROSTER_ACTION),
        ("liveness", ROSTER_LIVENESS),
    )
    lines = []
    for key, label in labels:
        cell = roster.get(key)
        if not isinstance(cell, Mapping) or cell.get("stamp") != "MEASURED":
            lines.append(_clip(f"  {label} {ROSTER_UNKNOWN}", width))
            continue
        value = cell.get("value")
        age = cell.get("age_seconds")
        if not isinstance(value, str) or not isinstance(age, int) or isinstance(age, bool):
            lines.append(_clip(f"  {label} {ROSTER_UNKNOWN}", width))
            continue
        if value == "no_report_since" and isinstance(cell.get("named_time"), str):
            shown = f"{ROSTER_NO_REPORT} {cell['named_time']}"
        elif value == "recent_report":
            shown = ROSTER_REPORTED
        else:
            shown = value
        lines.append(_clip(
            f"  {label} {ROSTER_MEASURED} {shown} {ROSTER_AGE} {age}s",
            width,
        ))
    return lines


def _node_line(
    node: Mapping[str, object],
    selected: bool,
    width: int,
    node_width: int,
    activity_by_node: Mapping[str, Sequence[int]] | None = None,
) -> str:
    marker = ">" if selected else " "
    node_id = str(node.get("node_id", UNKNOWN_LABEL))
    last = str(node.get("last_activity", UNKNOWN_LABEL))
    if "T" in last:
        last = last.split("T", 1)[1].removesuffix("Z")
    tide = node.get("tide")
    tide_flag = ""
    if isinstance(tide, Mapping) and tide.get("turnover_state") in {
        "directed", "state_flushed"
    }:
        tide_flag = f"  {TIDE_LABEL} {str(tide['turnover_state']).upper()}"
    activity = ""
    if activity_by_node is not None and node_id in activity_by_node:
        activity = "  " + activity_braille(activity_by_node[node_id])
    unpresented = int(node.get("delivered_unpresented", 0) or 0)
    unpresented_flag = (
        f"  {UNPRESENTED_LABEL} {unpresented}" if unpresented > 0 else ""
    )
    progress_flag = _message_progress_flag(node)
    pending = int(node.get("pending_at_pause", 0) or 0)
    pause_flag = f"  {PENDING_AT_PAUSE_LABEL} {pending}" if pending else ""
    line = (
        f"{marker} {node_id:<{node_width}} "
        f"{str(node.get('liveness', UNKNOWN_LABEL)).upper():<10} "
        f"{str(node.get('authority', 'none')).upper():<10} "
        f"{str(node.get('mutex', 'none')).upper():<10} "
        f"{int(node.get('inbox_depth', 0)):>5}  {last}{pause_flag}{progress_flag}{tide_flag}{unpresented_flag}{activity}"
    )
    return _clip(line, width)


def _message_progress_flag(node: Mapping[str, object]) -> str:
    progress = node.get("message_progress")
    if not isinstance(progress, Mapping):
        return ""
    if progress.get("state") == "unknown":
        return f"  {MESSAGE_PROGRESS_SHORT} {UNKNOWN_LABEL.upper()} " + str(progress["reason_code"])
    return f"  {MESSAGE_PROGRESS_SHORT} " + "/".join(
        str(progress[key]) for key in ("delivered", "acknowledged", "consumed")
    )


def _lamp(value: object) -> str:
    state = str(value).casefold()
    if state in {"present", "active", "held", "owned", "valid"}:
        return "●"
    if state in {"stale", "expiring", "degraded", "uncertain", "unknown"}:
        return "◐"
    return "○"


def _interactive_node_line(
    node: Mapping[str, object],
    selected: bool,
    width: int,
    node_width: int,
    activity_by_node: Mapping[str, Sequence[int]] | None = None,
) -> str:
    marker = ">" if selected else " "
    node_id = str(node.get("node_id", UNKNOWN_LABEL))
    last = str(node.get("last_activity", UNKNOWN_LABEL))
    if "T" in last:
        last = last.split("T", 1)[1].removesuffix("Z")
    tide = node.get("tide")
    tide_flag = ""
    if isinstance(tide, Mapping) and tide.get("turnover_state") in {
        "directed", "state_flushed"
    }:
        tide_flag = f"  {TIDE_LABEL} {str(tide['turnover_state']).upper()}"
    activity = ""
    if activity_by_node is not None and node_id in activity_by_node:
        activity = "  " + activity_braille(activity_by_node[node_id])
    unpresented = int(node.get("delivered_unpresented", 0) or 0)
    unpresented_flag = (
        f"  {UNPRESENTED_LABEL} {unpresented}" if unpresented > 0 else ""
    )
    progress_flag = _message_progress_flag(node)
    pending = int(node.get("pending_at_pause", 0) or 0)
    pause_flag = f"  {PENDING_AT_PAUSE_LABEL} {pending}" if pending else ""
    return _clip(
        f"{marker} {node_id:<{node_width}} "
        f"{_lamp(node.get('liveness')):^10} "
        f"{_lamp(node.get('authority', 'none')):^10} "
        f"{_lamp(node.get('mutex', 'none')):^10} "
        f"{int(node.get('inbox_depth', 0)):>5}  {last}{pause_flag}{progress_flag}{tide_flag}{unpresented_flag}{activity}",
        width,
    )


def _work_lines(model: HarborBoardModel, width: int, animation_progress: float) -> List[str]:
    total = len(model.work_items)
    completed = sum(
        1
        for item in model.work_items
        if item.get("readiness") == "done" or item.get("state") == "completed"
    )
    target = completed / total if total else 0.0
    geometry = settle_geometry(target, animation_progress)
    cells = 10
    filled = min(cells, round(geometry * cells))
    gauge = "▓" * filled + "░" * (cells - filled)
    lines = [_clip(f"{WORK_HEADER}  [{gauge}] {honest_percent(target):>3}%", width)]
    states = {
        "ready": WORK_READY,
        "blocked": WORK_BLOCKED,
        "claimed": WORK_CLAIMED,
        "done": WORK_DONE,
        "open": WORK_READY,
        "completed": WORK_DONE,
    }
    for item in model.work_items:
        holder = item.get("holder") or "-"
        readiness = str(item.get("readiness", item.get("state", "unknown")))
        label = states.get(readiness, UNKNOWN_LABEL)
        needs = item.get("needs", [])
        edges = "" if not needs else f"  {NEEDS_LABEL}{','.join(str(value) for value in needs)}"
        lines.append(
            _clip(
                f"  {label:<9} {item.get('title', '')}  {HOLDER_LABEL}{holder}{edges}",
                width,
            )
        )
    return lines


def _receipt_lines(model: HarborBoardModel, width: int) -> List[str]:
    combined = [
        *reversed(model.deliveries),
        *reversed(model.acknowledgments),
        *reversed(model.worker_receipts),
    ]
    lines = [RECEIPTS_HEADER]
    surfaced_outcomes = {
        (str(worker.get("node_id")), str(worker.get("outcome_code")))
        for worker in model.workers
        if worker.get("state") == "degraded" and worker.get("outcome_code") is not None
    }
    for receipt in combined[:4]:
        if receipt.get("kind") == "worker_receipt":
            outcome = receipt.get("outcome_code")
            repeated = (str(receipt.get("node_id")), str(outcome)) in surfaced_outcomes
            suffix = "" if outcome is None or repeated else " " + str(outcome).replace("_", " ").upper()
            lines.append(
                _clip(
                    f"  {WORKER_RECEIPT_LABEL:<8} {receipt.get('node_id', UNKNOWN_LABEL)} "
                    f"{str(receipt.get('transition', UNKNOWN_LABEL)).upper()}{suffix}",
                    width,
                )
            )
        else:
            kind = receipt.get("kind")
            if kind == "delivery_receipt":
                label = DELIVERY_LABEL
            elif kind == "delivered_unpresented":
                label = UNPRESENTED_LABEL
            else:
                label = ACK_LABEL
            count = len(receipt.get("item_ids", []))
            noun = ITEM_LABEL if count == 1 else ITEMS_LABEL
            lines.append(_clip(f"  {label:<8} {count} {noun}", width))
    if len(lines) == 1:
        lines.append("  " + NONE_LABEL)
    return lines


def _worker_lines(model: HarborBoardModel, width: int) -> List[str]:
    labels = {
        "claim": WORKER_CLAIM,
        "driving": WORKER_DRIVING,
        "degraded": WORKER_DEGRADED,
        "complete": WORKER_COMPLETE,
    }
    outcomes = {
        "process_died": WORKER_PROCESS_DIED,
        "process_timeout": WORKER_PROCESS_TIMEOUT,
        "process_start_failed": WORKER_PROCESS_START_FAILED,
        "adapter_error": WORKER_ADAPTER_ERROR,
        "adapter_malformed_output": WORKER_ADAPTER_MALFORMED,
        "credential_network_boundary_unruled": WORKER_BOUNDARY_UNRULED,
        "process_cancelled": WORKER_PROCESS_CANCELLED,
        "worker_authority_changed": WORKER_AUTHORITY_CHANGED,
        "authority_expired_mid_claim": WORKER_AUTHORITY_EXPIRED,
    }
    lines = [WORKERS_HEADER]
    titles = {
        str(item.get("id")): str(item.get("title", ""))
        for item in model.work_items
        if item.get("id") is not None
    }
    for worker in model.workers:
        state = str(worker.get("state", "unknown"))
        label = labels.get(state, UNKNOWN_LABEL)
        outcome = worker.get("outcome_code")
        suffix = "" if outcome is None else " " + outcomes.get(
            str(outcome), str(outcome).replace("_", " ").upper()
        )
        work_id = worker.get("work_item_id", UNKNOWN_LABEL)
        title = titles.get(str(work_id), "")
        work = _short_work_id(work_id)
        pairing = f"{title} [{work}]" if title else work
        lines.append(_clip(
            f"  {label:<9} {worker.get('node_id', UNKNOWN_LABEL)} "
            f"{worker.get('adapter', UNKNOWN_LABEL)} {pairing}{suffix}",
            width,
        ))
    if len(lines) == 1:
        lines.append("  " + NONE_LABEL)
    return lines


def _latest_worker_receipts(
    model: HarborBoardModel,
) -> Dict[str, Mapping[str, object]]:
    latest: Dict[str, Mapping[str, object]] = {}
    for receipt in model.worker_receipts:
        session_id = receipt.get("session_id")
        if isinstance(session_id, str):
            latest[session_id] = receipt
    return latest


def _interactive_worker_lines(model: HarborBoardModel, width: int) -> List[str]:
    labels = {
        "claim": WORKER_CLAIM,
        "driving": WORKER_DRIVING,
        "degraded": WORKER_DEGRADED,
        "complete": WORKER_COMPLETE,
    }
    outcomes = {
        "process_died": WORKER_PROCESS_DIED,
        "process_timeout": WORKER_PROCESS_TIMEOUT,
        "process_start_failed": WORKER_PROCESS_START_FAILED,
        "adapter_error": WORKER_ADAPTER_ERROR,
        "adapter_malformed_output": WORKER_ADAPTER_MALFORMED,
        "credential_network_boundary_unruled": WORKER_BOUNDARY_UNRULED,
        "process_cancelled": WORKER_PROCESS_CANCELLED,
        "worker_authority_changed": WORKER_AUTHORITY_CHANGED,
        "authority_expired_mid_claim": WORKER_AUTHORITY_EXPIRED,
    }
    titles = {
        str(item.get("id")): str(item.get("title", ""))
        for item in model.work_items
        if item.get("id") is not None
    }
    latest = _latest_worker_receipts(model)
    ordered = sorted(
        enumerate(model.workers),
        key=lambda pair: (0 if pair[1].get("state") == "degraded" else 1, pair[0]),
    )
    lines = []
    for refusal in reversed(model.worker_refusals):
        reason = str(refusal.get("reason_code", UNKNOWN_LABEL)).replace("_", " ").upper()
        receipt_id = str(refusal.get("id", UNKNOWN_LABEL))
        lines.append(
            _clip(
                f"  {VIOLATION_PREFIX}{reason} · {receipt_id} "
                f"{refusal.get('node_id', UNKNOWN_LABEL)} "
                f"{refusal.get('adapter', UNKNOWN_LABEL)}",
                width,
            )
        )
    for _index, worker in ordered:
        state = str(worker.get("state", "unknown"))
        label = labels.get(state, UNKNOWN_LABEL)
        outcome = worker.get("outcome_code")
        outcome_text = "" if outcome is None else outcomes.get(
            str(outcome), str(outcome).replace("_", " ").upper()
        )
        if outcome_text and str(outcome) in _RED_WORKER_OUTCOMES:
            outcome_text = VIOLATION_PREFIX + outcome_text
        work_id = worker.get("work_item_id", UNKNOWN_LABEL)
        title = titles.get(str(work_id), "")
        work = _short_work_id(work_id)
        pairing = f"{title} [{work}]" if title else work
        suffix = "" if not outcome_text else " " + outcome_text
        receipt = latest.get(str(worker.get("session_id")))
        coordinate = ""
        if state == "degraded" and receipt is not None:
            coordinate = f" · {receipt.get('id', UNKNOWN_LABEL)}"
        prefix = (
            f"  {label:<9}{suffix}{coordinate} "
            if state == "degraded"
            else f"  {label:<9}"
        )
        trailing_outcome = "" if state == "degraded" else suffix
        lines.append(
            _clip(
                f"{prefix}{worker.get('node_id', UNKNOWN_LABEL)} "
                f"{worker.get('adapter', UNKNOWN_LABEL)} {pairing}{trailing_outcome}",
                width,
            )
        )
    return lines or ["  " + NONE_LABEL]


def _consumption_lines(model: HarborBoardModel, width: int) -> List[str]:
    state = str(model.consumption.get("state", UNKNOWN_LABEL)).replace("_", " ").upper()
    coordinate = str(model.consumption.get("coordinate", UNKNOWN_LABEL))
    lines = [_clip(f"{CONSUMPTION_HEADER}  {state}", width)]
    lines.append(_clip(f"  {COORDINATE_LABEL} {coordinate}", width))
    return lines


def _effect_lines(model: HarborBoardModel, width: int) -> List[str]:
    attention = model.effects.get("attention", ())
    compensation = model.effects.get("compensation_counts", {})
    if (
        not isinstance(attention, (list, tuple))
        or not isinstance(compensation, Mapping)
    ):
        return []
    proposed = int(compensation.get("proposed", 0))
    executed = int(compensation.get("executed", 0))
    lines = []
    confirmed = 0
    labels = {
        "unknown": EFFECT_UNKNOWN_ALERT,
        "incomplete": EFFECT_INCOMPLETE_ALERT,
        "failed": EFFECT_FAILED_ALERT,
    }
    for row in attention:
        if not isinstance(row, Mapping):
            return []
        state = row.get("state")
        count = row.get("count")
        if (
            state not in {"unknown", "incomplete", "failed", "confirmed"}
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count < 0
        ):
            return []
        if state == "confirmed":
            confirmed = count
        elif count:
            lines.append(_clip(f"{labels[state]} {count}", width))
    if not any((lines, confirmed, proposed, executed)):
        return []
    lines.append(_clip(
        f"{EFFECTS_HEADER} {EFFECT_CONFIRMED_LABEL}{confirmed} "
        f"{EFFECT_COMPENSATION_LABEL}{EFFECT_PROPOSED_LABEL}{proposed} "
        f"{EFFECT_EXECUTED_LABEL}{executed}",
        width,
    ))
    return lines


def _detail_lines(model: HarborBoardModel, width: int, selected: int) -> List[str]:
    if not model.nodes:
        return []
    index = max(0, min(selected, len(model.nodes) - 1))
    node = model.nodes[index]
    visible = node.get("visible_message_id") or NONE_LABEL
    lines = [
        _clip(f"{DETAIL_LABEL} {node.get('node_id', UNKNOWN_LABEL)}", width),
        _clip(f"  {ROLE_LABEL} {node.get('role', UNKNOWN_LABEL)}", width),
        _clip(f"  {VISIBLE_MAIL_LABEL} {visible}", width),
    ]
    if node.get("fleet_presence"):
        lines.append(_clip(str(node["fleet_presence"]), width))
    progress = node.get("message_progress")
    if isinstance(progress, Mapping):
        counts = (UNKNOWN_LABEL.upper() + " " + str(progress["reason_code"])) if progress.get("state") == "unknown" else " / ".join(str(progress[key]) for key in ("delivered", "acknowledged", "consumed"))
        lines.append(_clip(f"  {MESSAGE_PROGRESS_LABEL} {counts}", width))
    execution = node.get("car_execution")
    if isinstance(execution, Mapping):
        state = execution.get("state", "UNKNOWN")
        binding = execution.get("car_binding") or {}
        lines.append(_clip("  CAR " + str(state) + " " + str(binding.get("row", "")), width))
        lines.append(_clip("  CAUSE " + str(execution.get("reason", "UNKNOWN")), width))
        latest = execution.get("latest_execution")
        if isinstance(latest, Mapping):
            # Refusal BODY is data. Escape controls before terminal rendering.
            if latest.get("command") is not None:
                lines.append(_clip("  ACTION " + str(latest["command"]), width))
            if latest.get("detail") is not None:
                lines.append(_clip("  DETAIL " + json.dumps(latest["detail"], ensure_ascii=True), width))
            source = latest.get("source_binding")
            if isinstance(source, Mapping) and latest.get("source_kind") == "cursor_host":
                lines.append(_clip("  CURSOR LOOP ENDED " + _host_text(source.get("status"))
                    + "; loop_count=" + _host_text(source.get("loop_count")), width))
            if isinstance(source, Mapping) and latest.get("event") == "tool_request_refused":
                lines.append(_clip("  FACT tool request refused at " + _host_text(source.get("observed_at"))
                    + "; tool=" + _host_text(source.get("tool_name")), width))
            if isinstance(source, Mapping) and latest.get("source_kind") == "desktop_host":
                lines.append(_clip("  FACT " + _host_text(source.get("harness")) + " "
                    + _host_text(source.get("notification_type")) + " observed at "
                    + _host_text(source.get("observed_at")), width))
                if source.get("native_prompt_id") is None:
                    lines.append(_clip("  SESSION SCOPED; native turn identity absent", width))
        support = execution.get("host_callbacks")
        if isinstance(support, Mapping):
            for key, label in (("pending_approval", "PENDING APPROVAL"), ("ended_turn", "ENDED TURN")):
                row = support.get(key)
                if isinstance(row, Mapping) and row.get("state") == "UNKNOWN":
                    lines.append(_clip("  " + label + " UNKNOWN " + _host_text(row.get("reason")), width))
    approval = execution.get("host_approval") if isinstance(execution, Mapping) else None
    lines.extend(_host_approval_lines(approval, width))
    waiting = node.get("stop_waiting")
    if isinstance(waiting, Mapping):
        state = "STOP_WAITING" if waiting.get("state") == "STOP_WAITING" else "UNKNOWN"
        reason = waiting.get("reason")
    else:
        state, reason = "UNKNOWN", "stop_observation_absent"
    lines.append(_clip("  STOP " + state + " " + _host_text(reason), width))
    # Stop attempts and live waiter ownership supply no Codex completion fact.
    latest = execution.get("latest_execution") if isinstance(execution, Mapping) else None
    if isinstance(latest, Mapping) and latest.get("source_kind") == "desktop_host":
        source = latest["source_binding"]
        if latest.get("event") == "ended":
            label = "RESPONSE ENDED" if source.get("native_prompt_id") else "SESSION IDLE"
            lines.append(_clip("  " + label + " FACT native_idle_notification", width))
        else:
            lines.append(_clip("  TURN ENDED UNKNOWN desktop_completion_not_observed", width))
    else:
        lines.append(_clip("  TURN ENDED UNKNOWN stop_is_not_turn_completion", width))
    attention = node.get("seat_attention")
    holds = node.get('project_holds', {})
    from .holds import hold_line
    for hold in holds.get('holds', []):
        lines.append(_clip('  ' + hold_line(hold), width))
    if holds.get('partial_records'):
        lines.append(_clip('  HOLD history partial: ' + str(holds['partial_records']) + ' record(s)', width))
    from .inbound_hold import inbound_hold_lines
    lines.extend(_clip('  ' + line, width) for line in inbound_hold_lines(node.get('inbound_holds')))
    if isinstance(attention, Mapping) and attention.get("state") == "unknown":
        lines.extend(_attention_text_lines(attention, width))
    tide = node.get("tide")
    if isinstance(tide, Mapping) and tide.get("turnover_state") in {
        "directed", "state_flushed"
    }:
        lines.append(
            _clip(f"  {TIDE_LABEL} {str(tide['turnover_state']).upper()}", width)
        )
    lines.extend(_roster_lines(node, width))
    return lines


def _adhoc_lines(model: HarborBoardModel, width: int) -> List[str]:
    rows = model.adhoc_threads.get("profiles", [])
    return [_clip("ADHOC " + str(row.get("node_id", "?")) + " "
        + str(row.get("adapter", "?")) + " "
        + str(row.get("phase", "unknown")) + " PROVIDER "
        + str(row.get("provider_status", {}).get("value", "unknown")).upper(), width)
        for row in rows[:20]]


def _host_text(value):
    """Escape observation metadata as terminal-safe data, including absences."""
    if value is None:
        return "UNKNOWN"
    rendered = json.dumps(value, ensure_ascii=True)
    return rendered[1:-1] if isinstance(value, str) else rendered


def _host_approval_lines(approval, width):
    if not isinstance(approval, Mapping):
        return [_clip("  APPROVAL UNKNOWN host_observation_absent", width)]
    state = "FACT" if approval.get("state") == "FACT" else "UNKNOWN"
    lines = [_clip("  APPROVAL " + state + " " + _host_text(approval.get("reason")), width)]
    if state == "FACT":
        if approval.get("reason") == "interrupted":
            lines.append(_clip("  FACT turn interrupted at " + _host_text(approval.get("observed_at")), width))
        else:
            lines.append(_clip("  FACT permission requested at " + _host_text(approval.get("observed_at"))
                + " for " + _host_text(approval.get("tool_name"))
                + "; no later host event recorded for this session", width))
    if state == "UNKNOWN" and approval.get("reason") == "host_observation_storage_not_writable" and approval.get("errno") is not None:
        lines.append(_clip("  STORAGE errno=" + _host_text(approval["errno"]), width))
    if approval.get("observed_cursor_version") is not None:
        lines.append(_clip("  ABSENCE BASELINE Cursor " + _host_text(approval["observed_cursor_version"]), width))
    if approval.get("reopen_trigger") is not None:
        lines.append(_clip("  REOPEN " + _host_text(approval["reopen_trigger"]), width))
    return lines


def _attention_text_lines(attention: Mapping[str, object], width: int) -> List[str]:
    facts, ambiguity = str(attention["detail"]).rsplit(". ", 1)
    return [line for text in (facts + ".", ambiguity, str(attention["remedy"]))
            for line in wrap(text, width=max(1, width))]


def _seat_attention_lines(model: HarborBoardModel, width: int) -> List[str]:
    lines = []
    for node in model.nodes:
        attention = node.get("seat_attention")
        if isinstance(attention, Mapping) and attention.get("state") == "unknown":
            lines.append(_clip("! SEAT ATTENTION UNKNOWN", width))
            lines.extend(_attention_text_lines(attention, width))
    return lines


def _denial_lines(model: HarborBoardModel, width: int) -> List[str]:
    counts: Dict[tuple[str, str, str], int] = {}
    newest: Dict[tuple[str, str, str], Mapping[str, object]] = {}
    order: List[tuple[str, str, str]] = []
    for denial in reversed(model.denials):
        key = (
            str(denial.get("reason_code", "unknown")),
            str(denial.get("claimed_sender", "?")),
            str(denial.get("claimed_recipient", "?")),
        )
        counts[key] = counts.get(key, 0) + 1
        if key in newest:
            continue
        newest[key] = denial
        order.append(key)

    lines = []
    for key in order[:2]:
        denial = newest[key]
        count = counts[key]
        suffix = "" if count == 1 else f" ×{count}"
        lines.append(_clip(
            f"{DENIAL_LABEL} {str(denial.get('reason_code', 'unknown')).upper()} "
            f"{denial.get('claimed_sender', '?')} → {denial.get('claimed_recipient', '?')}{suffix}",
            width,
        ))
    hidden = sum(counts[key] for key in order[2:])
    if hidden:
        lines.append(_clip(f"+{hidden} {OLDER_DENIALS_SUFFIX}", width))
    return lines


def _work_health(model: HarborBoardModel) -> str:
    degraded = [worker for worker in model.workers if worker.get("state") == "degraded"]
    if any(worker.get("outcome_code") == "process_died" for worker in degraded):
        return "died"
    if degraded:
        return "degraded"
    return "healthy"


def _interactive_work_lines(
    model: HarborBoardModel, width: int, animation_progress: float
) -> List[str]:
    total = len(model.work_items)
    lines: List[str] = []
    if total:
        completed = sum(
            1
            for item in model.work_items
            if item.get("readiness") == "done" or item.get("state") == "completed"
        )
        target = completed / total
        geometry = settle_geometry(target, animation_progress)
        cells = 10
        filled = min(cells, round(geometry * cells))
        gauge = "▰" * filled + "▱" * (cells - filled)
        lines.append(_clip(f"[{gauge}] {honest_percent(target):>3}%", width))
    else:
        lines.append(NONE_LABEL)
    states = {
        "ready": WORK_READY,
        "blocked": WORK_BLOCKED,
        "claimed": WORK_CLAIMED,
        "done": WORK_DONE,
        "open": WORK_READY,
        "completed": WORK_DONE,
    }
    for item in model.work_items:
        holder = item.get("holder") or "-"
        readiness = str(item.get("readiness", item.get("state", "unknown")))
        label = states.get(readiness, UNKNOWN_LABEL)
        needs = item.get("needs", [])
        edges = "" if not needs else f"  {NEEDS_LABEL}{','.join(str(value) for value in needs)}"
        lines.append(
            _clip(
                f"  {label:<9} {item.get('title', '')}  {HOLDER_LABEL}{holder}{edges}",
                width,
            )
        )
    return lines


def _panel(title: str, rows: Sequence[str], width: int) -> List[str]:
    panel_width = max(20, width)
    interior = panel_width - 2
    title_text = _clip(f" {title} ", interior)
    top = "╭" + title_text + "─" * (interior - len(title_text)) + "╮"
    body = ["│" + _clip(row, interior).ljust(interior) + "│" for row in rows]
    bottom = "╰" + "─" * interior + "╯"
    return [top, *body, bottom]


def _stale_lease_lines(lease: Mapping[str, object], width: int) -> List[str]:
    if str(lease.get("plane", "")) == "node":
        node_id = str(lease.get("node_id", "?"))
        expires_at = str(lease.get("expires_at", "?"))
        command = str(lease.get("retire_command", ""))
        return [
            _clip(f"{STALE_LABEL} {node_id} {expires_at}", width),
            command,
        ]
    return [
        _clip(
            f"{STALE_LABEL} {str(lease.get('plane', 'plane')).upper()} "
            f"{lease.get('subject_id', '?')} {HOLDER_LABEL}{lease.get('holder', '?')}",
            width,
        )
    ]


def _disk_watch_lines(model: HarborBoardModel, width: int) -> List[str]:
    from .doctor_disk_watch import disk_watch_line

    observation = model.effects.get("disk_watch")
    if not isinstance(observation, Mapping):
        return []
    line = disk_watch_line(observation)
    return [_clip(line, width)] if line is not None else []


def _stop_lines(model, width, height):
    import textwrap

    if not model.cross_stop:
        return []
    from .cross_stop import COMPACT, PLAIN, SHORT, _UNKNOWN

    def wrap(line):
        return textwrap.wrap(line, width=width, break_on_hyphens=False)

    commands = ("floati cross disable ", "floati cross status ")

    # Reserve the board heading, panel top, observation and hint. Never
    # let the final viewport crop turn qualified history into a claim.
    available = height - 6 if height is not None else None

    def fallback():
        for option in (wrap(_UNKNOWN) + wrap(PLAIN), wrap(COMPACT), wrap(SHORT)):
            if available is None or len(option) <= available:
                return option
        return []

    rows = []
    for line, after in zip(model.cross_stop, (*model.cross_stop[1:], "")):
        if line.startswith(commands):
            rows.extend([line] if len(line) <= width else wrap(PLAIN))
        elif line.endswith(" run") and after.startswith(commands) and len(after) > width:
            continue  # The command does not fit, and the line that names where it is stands alone.
        elif any(len(word) > width for word in line.split()):
            return fallback()
        else:
            rows.extend(wrap(line))
    if available is not None and len(rows) > available:
        return fallback()
    return rows


def _interactive_lines(
    model: HarborBoardModel,
    width: int,
    selected: int,
    animation_progress: float,
    detail_open: bool,
    activity_by_node: Mapping[str, Sequence[int]] | None = None,
    height: int | None = None,
    hints: str | None = None,
) -> List[str]:
    columns = max(1, int(width))
    width = max(20, columns)
    panel_content_width = max(18, width - 2)
    alerts = [_clip(f"{OBSERVED_LABEL} {model.observed_at}", panel_content_width)]
    stop_rows = _stop_lines(model, panel_content_width, height)
    alerts.extend(stop_rows)
    if model.fleet_presence:
        alerts.append(_clip(model.fleet_presence, panel_content_width))
    alerts.extend(_seat_attention_lines(model, panel_content_width))
    alerts.extend(_adhoc_lines(model, panel_content_width))
    alerts.extend(_disk_watch_lines(model, panel_content_width))
    effects = _effect_lines(model, panel_content_width)
    alerts.extend(
        line.replace(
            EFFECT_FAILED_ALERT,
            VIOLATION_PREFIX + EFFECT_FAILED_ALERT.removeprefix("! "),
            1,
        )
        if line.startswith(EFFECT_FAILED_ALERT)
        else line
        for line in effects
    )
    alerts.extend(_denial_lines(model, panel_content_width))
    if model.consumption.get("wake_state") == "unsatisfied_wake":
        alerts.append(_clip(UNSATISFIED_WAKE_LABEL, panel_content_width))
    for lease in model.stale_leases[:3]:
        alerts.extend(_stale_lease_lines(lease, panel_content_width))
    node_width = _node_width(model)
    node_rows = [_node_columns(node_width, panel_content_width)]
    if model.nodes:
        node_rows.extend(
            _interactive_node_line(
                node,
                index == selected,
                panel_content_width,
                node_width,
                activity_by_node,
            )
            for index, node in enumerate(model.nodes)
        )
    else:
        node_rows.append("  " + NO_NODES_LABEL)

    lines = [_clip("⊙ " + HEADER, width), _clip("~ ≈ ~", width), ""]
    stop_start = len(lines) + 2  # Panel border and observation precede the stop.
    lines.extend(_panel(NODE_COLUMN, [*alerts, "", *node_rows], width))
    if detail_open:
        lines.extend(("", *_panel(DETAIL_LABEL, _detail_lines(model, panel_content_width, selected), width)))
    lines.extend(("", *_panel(WORKERS_HEADER, _interactive_worker_lines(model, panel_content_width), width)))
    lines.extend(("", *_panel(WORK_HEADER, _interactive_work_lines(model, panel_content_width, animation_progress), width)))
    lines.extend(("", *_panel(CONSUMPTION_HEADER, _consumption_lines(model, panel_content_width)[1:], width)))
    lines.extend(("", *_panel(RECEIPTS_HEADER, _receipt_lines(model, panel_content_width)[1:], width)))
    if stop_rows and height is not None and columns < width:
        # The minimum-width board soft-wraps. The whole stop must survive
        # scrolling caused by every subsequent row, including the hint.
        from .tui_doors import _physical_row_count

        hint = _clip(HINT_BAR if hints is None else hints, width)
        suffix = "\n".join([*lines[stop_start:height - 1], hint or " "])
        if _physical_row_count(suffix, columns) > height:
            del lines[stop_start:stop_start + len(stop_rows)]
    return lines


def _replace_signal(text: str, token: str, color: str, body: str) -> str:
    return text.replace(token, color + token + RESET + body)


def _style_panel_body(text: str, palette: Mapping[str, str], health: str) -> str:
    body = palette["body"]
    styled = body + text + RESET
    styled = _VISIBLE_INBOX_COUNT.sub(
        lambda match: palette["activity"] + match.group(1) + RESET + body,
        styled,
    )
    replacements = (
        ("! DENIAL", palette["warning"]),
        ("! STALE", palette["warning"]),
        ("UNSATISFIED WAKE", palette["warning"]),
        ("DEGRADED", palette["warning"]),
        ("EXPIRED", palette["warning"]),
        ("SILENT", palette["warning"]),
        (VIOLATION_PREFIX + EFFECT_FAILED_ALERT.removeprefix("! "), palette["violation"]),
        (VIOLATION_PREFIX + WORKER_PROCESS_DIED, palette["violation"]),
        (VIOLATION_PREFIX + WORKER_PROCESS_START_FAILED, palette["violation"]),
        (VIOLATION_PREFIX + WORKER_ADAPTER_ERROR, palette["violation"]),
        (VIOLATION_PREFIX + WORKER_ADAPTER_MALFORMED, palette["violation"]),
        (VIOLATION_PREFIX + WORKER_BOUNDARY_UNRULED, palette["violation"]),
        (VIOLATION_PREFIX + "WORKER WORK ABSENT", palette["violation"]),
        ("DRIVING", palette["activity"]),
        ("COMPLETE", palette["healthy"]),
        ("●", palette["healthy"]),
        ("◐", palette["warning"]),
        ("○", palette["dim"]),
    )
    for token, color in replacements:
        styled = _replace_signal(styled, token, color, body)
    gauge_color = {
        "died": palette["violation"],
        "degraded": palette["warning"],
        "healthy": palette["healthy"],
    }[health]
    for glyph in ("▰", "▱"):
        styled = _replace_signal(styled, glyph, gauge_color, body)
    styled = _RECEIPT_ID.sub(
        lambda match: palette["dim"] + match.group(0) + RESET + body,
        styled,
    )
    if text.startswith(OBSERVED_LABEL):
        return palette["dim"] + text + RESET
    return styled


def _style_interactive_line(
    line: str, palette: Mapping[str, str], health: str
) -> str:
    if not line:
        return ""
    if line.startswith("⊙ "):
        body = palette["body"]
        styled = body + line + RESET
        styled = _replace_signal(styled, "⊙", palette["brand"], body)
        styled = _replace_signal(styled, "//", palette["brand"], body)
        return styled
    if line == "~ ≈ ~":
        return palette["waterline"] + line + RESET
    if line.startswith(("╭", "╰")):
        return palette["structure"] + line + RESET
    if line.startswith("│") and line.endswith("│"):
        inside = line[1:-1]
        return (
            palette["structure"]
            + "│"
            + RESET
            + _style_panel_body(inside, palette, health)
            + palette["structure"]
            + "│"
            + RESET
        )
    return _style_panel_body(line, palette, health)


def _raw_lines(
    model: HarborBoardModel,
    width: int,
    selected: int,
    animation_progress: float,
    detail_open: bool,
    activity_by_node: Mapping[str, Sequence[int]] | None = None,
) -> List[str]:
    lines = [
        _clip(HEADER, width),
        _clip(f"{OBSERVED_LABEL} {model.observed_at}", width),
    ]
    if model.fleet_presence:
        lines.append(_clip(model.fleet_presence, width))
    lines.extend(model.cross_stop)
    lines.extend(_disk_watch_lines(model, width))
    lines.extend(_effect_lines(model, width))
    lines.extend(_seat_attention_lines(model, width))
    lines.extend(_adhoc_lines(model, width))
    lines.extend(_denial_lines(model, width))
    if model.consumption.get("wake_state") == "unsatisfied_wake":
        lines.append(_clip(UNSATISFIED_WAKE_LABEL, width))
    for lease in model.stale_leases[:3]:
        lines.extend(_stale_lease_lines(lease, width))
    node_width = _node_width(model)
    lines.extend(("", _node_columns(node_width, width)))
    if model.nodes:
        for index, node in enumerate(model.nodes):
            lines.append(
                _node_line(
                    node,
                    index == selected,
                    width,
                    node_width,
                    activity_by_node,
                )
            )
            lines.extend(_roster_lines(node, width))
    else:
        lines.append("  " + NO_NODES_LABEL)
    if detail_open:
        lines.extend(("", *_detail_lines(model, width, selected)))
    quiet = (
        not model.work_items
        and not model.workers
        and not model.deliveries
        and not model.acknowledgments
        and not model.worker_receipts
        and not model.denials
        and not model.worker_refusals
        and not _effect_lines(model, width)
        and model.consumption.get("state") == "caught_up"
    )
    if quiet:
        work = _work_lines(model, width, animation_progress)[0]
        calm = (
            f"{work}  {CONSUMPTION_HEADER} CAUGHT UP  "
            f"{WORKERS_HEADER} {NONE_LABEL}  {RECEIPTS_HEADER} {NONE_LABEL}"
        )
        lines.extend(("", _clip(calm, width)))
        return lines
    lines.append("")
    lines.extend(_work_lines(model, width, animation_progress))
    lines.append("")
    lines.extend(_consumption_lines(model, width))
    lines.append("")
    lines.extend(_worker_lines(model, width))
    lines.append("")
    lines.extend(_receipt_lines(model, width))
    return lines


def render_frame(
    model: HarborBoardModel,
    width: int,
    height: int,
    *,
    selected: int,
    color: bool,
    color_tier: str = "256",
    animation_progress: float = 1.0,
    detail_open: bool = False,
    activity_by_node: Mapping[str, Sequence[int]] | None = None,
    hints: str | None = None,
    panel: Sequence[str] | None = None,
) -> str:
    viewport_width = max(20, int(width))
    viewport_height = max(4, int(height))
    # Ask replaces the hint. Reserve its wrapped rows before choosing
    # stop guidance, including when the draft changes height.
    board_rows = viewport_height - 1 if panel is None else max(0, int(height) - len(panel))
    content = _interactive_lines(
        model,
        width,
        selected,
        animation_progress,
        detail_open,
        activity_by_node,
        height=board_rows + 1,
        hints=hints if panel is None else "",
    )
    content = content[:board_rows]
    if panel is None:
        content.append(_clip(HINT_BAR if hints is None else hints, viewport_width))
    if color:
        palette = _PALETTE_16 if color_tier == "16" else _PALETTE_256
        health = _work_health(model)
        content = [
            _style_interactive_line(line, palette, health) for line in content
        ]
    if panel is not None:
        content.extend(panel)
    return "\n".join(content)


def node_row_positions(
    model: HarborBoardModel, width: int, height: int | None = None
) -> tuple[int, ...]:
    """Return one-based terminal rows occupied by vessel records."""

    viewport_width = max(20, int(width))
    raw = _interactive_lines(model, width, 0, 1.0, False, height=height)
    node_width = _node_width(model)
    positions = []
    cursor = 0
    for index, node in enumerate(model.nodes):
        target = _interactive_node_line(
            node, index == 0, viewport_width - 2, node_width
        )
        cursor = next(
            row
            for row in range(cursor, len(raw))
            if target in raw[row]
        )
        row = cursor + 1
        if height is None or row <= max(0, int(height) - 1):
            positions.append(row)
        cursor += 1
    return tuple(positions)


def node_activity_positions(
    model: HarborBoardModel,
    width: int,
    height: int,
    activity_by_node: Mapping[str, Sequence[int]],
) -> Dict[str, tuple[int, int]]:
    """Return exact visible row/column coordinates of rendered braille twins."""

    viewport_width = max(20, int(width))
    viewport_height = max(4, int(height))
    raw = _interactive_lines(
        model,
        width,
        0,
        1.0,
        False,
        activity_by_node,
        height=viewport_height,
    )
    node_width = _node_width(model)
    positions: Dict[str, tuple[int, int]] = {}
    cursor = 0
    for index, node in enumerate(model.nodes):
        node_id = str(node.get("node_id", UNKNOWN_LABEL))
        if node_id not in activity_by_node:
            continue
        target = _interactive_node_line(
            node,
            index == 0,
            viewport_width - 2,
            node_width,
            activity_by_node,
        )
        cursor = next(
            row
            for row in range(cursor, len(raw))
            if target in raw[row]
        )
        row = cursor + 1
        glyphs = activity_braille(activity_by_node[node_id])
        column = raw[cursor].find(glyphs) + 1
        if row <= viewport_height - 1 and column > 0:
            positions[node_id] = (row, column)
        cursor += 1
    return positions


def render_plain_dump(model: HarborBoardModel, width: int = 120) -> str:
    viewport_width = max(20, int(width))
    lines = _raw_lines(model, viewport_width, 0, 1.0, False)
    if lines:
        lines = lines[1:]
    return PLAIN_PREFIX + "\n" + "\n".join(lines) + "\n"
