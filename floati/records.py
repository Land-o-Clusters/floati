"""Dependency-free exact validators for durable v0 record kinds."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional

from .errors import IntegrityFailure, ProtocolRefusal
from .ids import uuid7_hex
from .root import IDENTIFIER_PATTERN
from .adhoc_records import ADHOC_KINDS, ADHOC_RECORD_VERSIONS, ADHOC_SPECS, validate_adhoc_record
from .needs_records import NEEDS_KINDS, NEEDS_SPECS, validate_needs_record
from .territory_records import TERRITORY_KINDS, TERRITORY_SPECS, validate_territory_record
from .t3_dispatch_records import (
    EXTENDED_CHILD_LINK_KIND, EXTENDED_CHILD_LINK_SPEC, T3_DISPATCH_KINDS,
    T3_DISPATCH_SPECS, WORK_LINK_KIND, WORK_LINK_SPEC, validate_extended_child_link,
    validate_t3_dispatch, validate_work_link,
)
from .inbound_hold_records import INBOUND_HOLD_KINDS, INBOUND_HOLD_SPECS, validate_inbound_hold_record


_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{3})?Z$")
_UUID7 = r"[0-9a-f]{12}7[0-9a-f]{3}[89ab][0-9a-f]{15}"
_PROVIDER_UUID7 = (
    r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-"
    r"[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)
_REPOSITORY = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)?$")
_DECISION_REPOSITORY_SEGMENT = re.compile(
    r"^[A-Za-z0-9_-](?:[A-Za-z0-9._-]{0,61}[A-Za-z0-9_-])?$"
)
_CAPABILITY = re.compile(r"^[a-z0-9](?:[a-z0-9._-]{0,126}[a-z0-9])?$")
_GIT_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_INTAKE_SOURCE_ID = re.compile(
    r"^(?:file:[A-Za-z0-9._][A-Za-z0-9._/-]{0,255}|"
    r"github:[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}#[1-9][0-9]{0,9})$"
)
_INTAKE_PAYLOAD_PATH = re.compile(
    r"^intake/v0/intake-snapshot-[0-9a-f]{32}\.json$"
)
_DECISION_SOURCE_PATTERNS = (
    re.compile(r"^run:run-" + _UUID7 + r"$"),
    re.compile(r"^attempt:attempt-" + _UUID7 + r"$"),
    re.compile(r"^contract:task-contract-" + _UUID7 + r"$"),
    re.compile(r"^receipt:(?:worker-receipt|acceptance-receipt)-" + _UUID7 + r"$"),
    re.compile(r"^decision:decision-" + _UUID7 + r"$"),
)
_DECISION_DOC_SOURCE = re.compile(r"^doc:(.+)@(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_DECISION_AUTHOR_AUTHORITIES = frozenset({"operator", "architect", "worker"})
_BIDI_CONTROLS = frozenset(
    {"LRE", "RLE", "LRO", "RLO", "PDF", "LRI", "RLI", "FSI", "PDI", "BN"}
)
_ASCII_TERMINAL_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NON_VISIBLE_ASCII = re.compile(r"[^\x20-\x7e]")
_RETIRED_NAME = bytes.fromhex("736c6970776179").decode("ascii")
# The wake-hold decision domain, hoisted to module scope in the shape
# floati/jsonl.py already ships: the token from hex, the domain from the token,
# the sha256 preimage from the domain. Built as a LOCAL it produced the right
# bytes and still failed its pin, because the call-site pin resolves the
# preimage against this module's namespace -- a domain a reader cannot reach
# without executing the function is one the pin cannot read either. Hoisting is
# therefore not style: it is what makes the value checkable. Not one runtime
# byte moves; ledgers written before the rename still read.
WAKE_HOLD_DECISION_DOMAIN = _RETIRED_NAME + "-wake-hold-decision-v1"
_WAKE_HOLD_DECISION_PREIMAGE = WAKE_HOLD_DECISION_DOMAIN.encode("ascii") + b"\0"
READER_VERSION = "0"


@dataclass(frozen=True)
class HoldReceipt:
    """Version-one authoring shape; historical projection lives in holds.py."""

    id: str
    tenant_id: str
    timestamp: str
    node_id: str
    reason: Optional[str]
    started_at: Optional[str]
    expected_release: Optional[str]
    phase: str
    released_at: Optional[str]
    predecessor_receipt_id: Optional[str]
    idempotency_key: str
    schema_version: int = 1
    kind: str = "hold_receipt"

    def to_dict(self) -> Dict[str, Any]:
        return validate_record(asdict(self), self.tenant_id,
                               frozenset({"hold_receipt"}), integrity=False)

    @staticmethod
    def validate_authoring(record, refuse):
        if type(record['schema_version']) is not int or record['schema_version'] != 1:
            refuse('schema_version_invalid', 'new hold records require version one')
        if not _identifier(record['node_id']):
            refuse('hold_node_invalid', 'hold needs one bounded node identifier')
        if not _identifier(record['idempotency_key']):
            refuse('hold_key_invalid', 'hold needs one bounded idempotency key')
        if record['phase'] not in {'held', 'released'}:
            refuse('hold_phase_invalid', 'hold phase must be held or released')
        reason = record['reason']
        if not (reason is None and record['phase'] == 'released'):
            if (not isinstance(reason, str) or not reason.strip()
                    or any(unicodedata.category(c).startswith('C') for c in reason)
                    or len(reason.encode('utf-8')) > 1024):
                refuse('hold_reason_invalid', 'reason must be visible text within 1024 UTF-8 bytes')
        for field in ('started_at', 'expected_release', 'released_at'):
            if record[field] is not None:
                _timestamp_value(record[field], field, refuse)
        if record['phase'] == 'held':
            if record['started_at'] is None or record['released_at'] is not None or record['predecessor_receipt_id'] is not None:
                refuse('hold_phase_invalid', 'a new hold needs start time and no terminal predecessor')
        else:
            _record_ref(record['predecessor_receipt_id'], 'hold-', 'predecessor_receipt_id', refuse)
            if record['released_at'] is None:
                refuse('hold_phase_invalid', 'release needs its terminal timestamp')


QUIET_KINDS = frozenset({"quiet_window_receipt", "quiet_exposure_receipt"})
QUIET_PHASES = frozenset({"settling", "not_opened", "opened", "pause_intent", "paused",
                          "pause_cancelled", "resume_intent", "resume_refused", "pause_resolved", "release_pending", "released"})


def _validate_quiet(record, refuse):
    """NET-QUIET-1 authoring shape; projection lives in quiet_window.py."""
    _record_ref(record["window_id"], "quiet-window-", "window_id", refuse)
    for field in ("interval", "cpu", "facts"):
        if field in record and not isinstance(record[field], dict):
            refuse(field + "_invalid", field + " must be an object")
    if record["kind"] == "quiet_window_receipt":
        if not _identifier(record["node_id"]):
            refuse("node_id_invalid", "a quiet window names one bounded operator node")
        if not _identifier(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "a quiet window needs one bounded idempotency key")
        _enum(record["phase"], set(QUIET_PHASES), "phase", refuse)
        load = record["load"]
        if load is not None and (not isinstance(load, list) or len(load) != 3 or any(
                isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in load)):
            refuse("load_invalid", "load is null or three finite load averages")
        return
    _enum(record["scope"], {"seat", "outside_reach"}, "scope", refuse)
    if record["scope"] == "seat" and not _identifier(record["node_id"]):
        refuse("node_id_invalid", "a seat exposure names one bounded node")
    if record["scope"] == "outside_reach" and record["node_id"] is not None:
        refuse("node_id_invalid", "work outside every seat names no node")
    _enum(record["observation"], {"observed", "no_workspace"}, "observation", refuse)
    _enum(record["hold_reason"], {"building_or_testing", "writing_only", "actor", "exempt",
                                  "no_workspace", "not_enrolled"}, "hold_reason", refuse)
    if not isinstance(record["held"], bool):
        refuse("held_invalid", "held must be a boolean")
    if not isinstance(record["processes"], list) or len(record["processes"]) > 64:
        refuse("processes_invalid", "processes must be a list of at most 64 rows")
    truncated = record["processes_truncated"]
    if isinstance(truncated, bool) or not isinstance(truncated, int) or truncated < 0:
        refuse("processes_truncated_invalid", "processes_truncated must be a non-negative integer")


_COMMON = frozenset(("schema_version", "id", "tenant_id", "timestamp", "kind"))
ASK_RECORD_KINDS = frozenset({
    "ask_question", "ask_presentation", "ask_answer", "ask_decline", "ask_timeout",
})
WAKE_HOLD_KINDS = frozenset({"delivery_receipt", "delivered_unpresented", "wake_hold_receipt"})
HOOK_BURN_EFFECT_CLASSES = frozenset(
    {
        "bus_path_created",
        "bus_path_modified",
        "bus_path_removed",
        "no_observable_effect",
        "stderr_diagnostic",
        "stdout_emitted",
        "stop_decision_blocked",
    }
)
HOOK_BURN_INVOCATION_SOURCES = frozenset({"harness_executed", "live_codex_stop"})
HOOK_BURN_NULLABLE_FIELDS = frozenset({"capture_sha256"})
_HOOK_BURN_PATH_SHAPE = re.compile(r"<[a-z][a-z0-9-]{0,62}>(?:/[A-Za-z0-9._-]{1,255}){1,32}")
_HOOK_BURN_RELEASE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?")
WAKE_ATTEMPT_REFUSED_REASONS = frozenset(
    {
        "wake_envelope_not_owned",
        "wake_decision_missing",
        "wake_decision_mismatch",
        "wake_prompt_failed",
        "wake_hook_untrusted",
        "wake_hook_modified",
        "wake_hook_disabled",
        "wake_daemon_adapter_timeout",
        "wake_daemon_adapter_unavailable",
        "wake_daemon_adapter_nonzero",
        "wake_daemon_adapter_unknown",
        "wake_target_thread_dead",
        "wake_daemon_cursor_output_empty",
        "wake_daemon_cursor_output_invalid",
        "wake_daemon_cursor_result_invalid",
        "wake_daemon_grok_output_empty",
        "wake_daemon_grok_output_invalid",
        "wake_daemon_grok_result_invalid",
        "wake_daemon_zcode_output_empty",
        "wake_daemon_zcode_output_invalid",
        "wake_daemon_zcode_result_invalid",
    }
)
EFFECT_KINDS = frozenset({
    "effect_intent", "effect_dispatched", "effect_acknowledged",
    "effect_confirmed", "effect_failed", "effect_unknown",
    "effect_reconciled", "compensation_proposed", "compensation_executed",
})
EFFECT_TYPES = frozenset({
    "git_ref_update", "git_remote_ref_update", "github_mutation",
    "deployment", "shell_command", "external_api",
})
EFFECT_TARGET_KINDS = frozenset({
    "git_ref", "git_remote_ref", "github_resource", "deployment_target",
    "shell_environment", "external_api_resource",
})
EFFECT_DISPATCH_ADAPTERS = frozenset({
    "git_local", "git_remote_explicit", "github_explicit", "deployment_explicit",
    "shell_explicit", "external_api_explicit",
})
EFFECT_FAILURE_REASONS = frozenset({
    "destination_rejected", "destination_conflict", "request_invalid",
    "authorization_denied", "effect_not_applied", "budget_exceeded",
})
EFFECT_UNKNOWN_REASONS = frozenset({
    "adapter_unavailable", "confirmation_absent", "process_lost",
    "destination_unqueryable", "evidence_malformed", "reconciliation_inconclusive",
})
EFFECT_COMPENSATION_REASONS = frozenset({
    "operator_requested", "effect_failed", "effect_superseded", "policy_required",
})
EFFECT_SPEND_STATUSES = frozenset({"complete", "partial", "unknown"})
EFFECT_BINDING_FIELDS = frozenset({
    "operation_id", "run_id", "item_id", "attempt_id", "attempt_started_id",
    "fence_token", "effect_type", "target", "request_digest", "idempotency_key",
    "expected_confirmation", "reconciliation_adapter", "risk_class", "budget_claim",
})
_EFFECT_TARGET_BY_TYPE = {
    "git_ref_update": "git_ref", "git_remote_ref_update": "git_remote_ref",
    "github_mutation": "github_resource", "deployment": "deployment_target",
    "shell_command": "shell_environment", "external_api": "external_api_resource",
}
_EFFECT_RECONCILIATION_ADAPTERS = frozenset({
    "git_local", "git_remote_explicit", "github_explicit", "deployment_explicit", "none",
})
_EFFECT_SPECS: Mapping[str, tuple[str, FrozenSet[str]]] = {
    "effect_intent": ("effect-intent-", _COMMON | EFFECT_BINDING_FIELDS | {"requested_by", "approval_request_id", "approval_decision_id", "approval_consumption_id", "intended_at_testimony"}),
    "effect_dispatched": ("effect-dispatched-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "dispatch_adapter", "dispatch_evidence_digest", "dispatched_at_testimony"}),
    "effect_acknowledged": ("effect-acknowledged-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "effect_dispatched_id", "acknowledgement_digest", "acknowledged_at_testimony"}),
    "effect_confirmed": ("effect-confirmed-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "effect_dispatched_id", "effect_acknowledged_id", "confirmation", "confirmation_evidence_digest", "measured_spend", "confirmed_at_testimony"}),
    "effect_failed": ("effect-failed-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "effect_dispatched_id", "reason_code", "failure_evidence_digest", "spend_status", "measured_spend", "failed_at_testimony"}),
    "effect_unknown": ("effect-unknown-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "effect_dispatched_id", "reason_code", "unknown_evidence_digest", "spend_status", "measured_spend", "unknown_at_testimony"}),
    "effect_reconciled": ("effect-reconciled-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "prior_effect_evidence_id", "reconciled_outcome", "reconciliation_evidence_digest", "confirmation", "spend_status", "measured_spend", "reconciled_at_testimony"}),
    "compensation_proposed": ("compensation-proposed-", _COMMON | EFFECT_BINDING_FIELDS | {"effect_intent_id", "source_effect_evidence_id", "reason_code", "compensation_plan_digest", "compensation_request_digest", "compensation_operation_id", "compensation_risk_class", "approval_request_id", "approval_decision_id", "approval_consumption_id", "proposed_at_testimony"}),
    "compensation_executed": ("compensation-executed-", _COMMON | EFFECT_BINDING_FIELDS | {"compensation_proposal_id", "compensation_operation_id", "compensation_terminal_evidence_id", "executed_at_testimony"}),
}


def _kind_prefix(kind: str) -> str:
    return kind.replace("_", "-") + "-"


_SPECS: Mapping[str, tuple[str, FrozenSet[str]]] = {
    "hold_receipt": ("hold-", _COMMON | {"node_id", "reason", "started_at", "expected_release", "phase", "released_at", "predecessor_receipt_id", "idempotency_key"}),
    "quiet_window_receipt": ("quiet-window-", _COMMON | {"window_id", "node_id", "phase", "idempotency_key", "load", "facts"}),
    "quiet_exposure_receipt": ("quiet-exposure-", _COMMON | {"window_id", "node_id", "scope", "observation", "held", "hold_reason", "interval", "cpu", "processes", "processes_truncated"}),
    "fleet_presence_receipt": ("fleet-presence-", _COMMON | {"actor", "mode", "since", "away_since", "predecessor_receipt_id", "idempotency_key"}),
    "cursor_presentation_receipt": ("cursor-presentation-", _COMMON | {
        "batch_id", "node_id", "acting_session_id", "workspace",
        "consent_receipt_id", "claim_receipt_id", "harness", "epoch_anchor",
        "phase", "item_ids", "event_prefix_digest", "delivery_prefix_digest",
        "acknowledgment_prefix_digest", "output_digest", "delivery_receipt_id",
    }),
    "stop_hold_receipt": ("stop-hold-", _COMMON | {
        "invocation_id", "node_id", "acting_session_id", "consent_receipt_id",
        "workspace", "harness", "started_at", "deadline_seconds", "phase",
    }),
    "send_readiness_observation": ("send-readiness-", _COMMON | {
        "envelope_id", "sender", "recipient", "observed_at", "readiness", "idempotency_key",
    }),
    "quota_receipt_record": (
        "quota-receipt-",
        _COMMON | {
            "provider", "endpoint_id", "facts", "idempotency_key",
            "receipt_digest",
        },
    ),
    "tide_policy_record": (
        "tide-policy-",
        _COMMON | {
            "node_id", "harness", "metric", "threshold", "action",
            "access_class", "stamp", "formula", "receipt_path", "state",
            "predecessor_policy_id", "idempotency_key",
        },
    ),
    "tide_receipt": (
        "tide-receipt-",
        _COMMON | {
            "node_id", "harness", "policy_id", "metric", "value",
            "threshold", "stamp", "access_class", "formula", "sources",
            "evaluation_state", "action", "crossing_epoch",
            "crossing_receipt_id", "state_flush_receipt_id", "envelope_id",
            "idempotency_key",
        },
    ),
    "tide_testimony_record": (
        "tide-testimony-",
        _COMMON | {
            "node_id", "harness", "metric", "value", "command",
            "access_class", "stamp", "formula", "receipt_path",
            "idempotency_key",
        },
    ),
    "ack_receipt": ("ack-", _COMMON | {"recipient", "item_ids"}),
    "consumption_receipt": ("consume-", _COMMON | {"recipient", "message_id", "worker_session_id", "acting_session_id", "ack_receipt_id", "source", "work_item_id", "idempotency_key"}),
    "authority_grant": ("authority-", _COMMON | {"subject_id", "holder", "epoch", "claimed_at", "renewed_at", "expires_at", "released_at", "ttl_seconds", "deadline_seconds", "state"}),
    "delivery_receipt": ("delivery-", _COMMON | {"recipient", "item_ids", "presentation_count"}),
    "delivered_unpresented": ("delivery-", _COMMON | {"recipient", "item_ids", "presentation_count", "presenter_evidence"}),
    "wake_hold_receipt": ("wake-hold-", _COMMON | {"recipient", "worker_session_id", "idempotency_key", "limit", "item_ids", "event_prefix_digest", "delivery_prefix_digest", "acknowledgment_prefix_digest", "decision_digest"}),
    "seat_teardown_receipt": ("seat-teardown-", _COMMON | {"node_id", "acting_session_id", "home", "workspace", "repo", "doc", "coordinate_digest", "idempotency_key", "started_receipt_id", "workspace_map_digest", "claim_receipt_id", "consent_receipt_id", "pushed_tip", "envelope_recipient", "report_note", "event_cutoff_ids", "ack_receipt_ids", "ack_cutoff_refs", "wake_cutoff_ids", "activity", "work_evidence", "abandoned_pause_intents", "pause_intent", "pause_receipt_id", "envelope_id", "step"}),
    "seat_board_receipt": ("seat-board-", _COMMON | {"node_id", "acting_session_id", "coordinate_digest", "idempotency_key", "step", "arm_receipt_id", "predecessor_receipt_id", "resume_receipt_id", "resume_outcome", "delivery_receipt_id", "ack_receipt_id", "item_ids"}),
    "seat_migration_receipt": ("seat-migration-", _COMMON | {"node_id", "workspace", "coordinator", "coordinate_digest", "idempotency_key", "declaration_created", "governance_created"}),
    "retired_home_disarm_receipt": ("retired-home-disarm-", _COMMON | {"node_id", "new_home", "homes_examined", "disarmed", "idempotency_key"}),
    "wake_attempt_receipt": ("wake-attempt-", _COMMON | {"node_id", "acting_session_id", "message_worker_session_id", "idempotency_key", "item_ids", "decision_receipt_id", "outcome", "reason_code"}),
    "bus_epoch_recovery_receipt": (
        "bus-epoch-recovery-",
        _COMMON | {
            "actor", "idempotency_key", "request_id", "roll_receipt_id",
            "direction", "reason_code", "archive_path", "archive_sha256",
            "observed_live_sha256",
        },
    ),
    "seat_teardown_epoch_verification": (
        "seat-teardown-epoch-verification-",
        _COMMON | {"teardown_receipt_id", "teardown_context_sha256",
            "outgoing_epoch_id", "roll_receipt_id", "roll_receipt_sha256",
            "report_envelope_id", "report_envelope_sha256", "verification"},
    ),
    "epoch_carry_verification": (
        "epoch-carry-verification-",
        _COMMON | {"roll_receipt_id", "roll_receipt_sha256", "carried_envelopes", "digest"},
    ),
    "epoch_history_commit": (
        "epoch-history-commit-",
        _COMMON | {"actor", "trigger", "verifier_version", "policy", "live_anchor",
            "previous_generation", "generation", "source_commitment", "chunks"},
    ),
    "epoch_archive_removal": (
        "epoch-archive-removal-",
        _COMMON | {"actor", "epoch_id", "archive_path", "archive_sha256",
            "object_sha256", "trigger"},
    ),
    "bus_epoch_roll_receipt": (
        "bus-epoch-roll-receipt-",
        _COMMON | {
            "archive_path", "actor", "idempotency_key",
            "invalidated_followers", "epoch_id", "span",
            "archive_sha256", "archive_file_count", "plane_counts",
        },
    ),
    "codex_wait_consent_receipt": ("codex-wait-consent-", _COMMON | {"node_id", "workspace", "workspace_map_digest", "hook_timeout_seconds", "wait_deadline_seconds", "state", "idempotency_key"}),
    "codex_wait_session_receipt": ("codex-wait-session-", _COMMON | {"node_id", "workspace", "workspace_map_digest", "acting_session_id", "operation", "state", "predecessor_receipt_id", "consent_receipt_id", "idempotency_key"}),
    "codex_wait_exhaustion_receipt": ("codex-wait-exhaustion-", _COMMON | {"node_id", "session_digest", "waited_seconds", "outcome", "idempotency_key"}),
    "wake_waiter_exit_receipt": ("wake-waiter-exit-", _COMMON | {"node_id", "session_digest", "reason_code", "waited_seconds", "idempotency_key"}),
    "wake_control_receipt": ("wake-control-", _COMMON | {"node_id", "session_digest", "operation", "state", "predecessor_receipt_id", "idempotency_key"}),
    "wake_daemon_consent_receipt": ("wake-daemon-consent-", _COMMON | {"node_id", "harness", "coordinate_digest", "adapter_version", "adapter_digest", "min_poll_seconds", "max_poll_seconds", "max_backoff_seconds", "activation_epoch", "operation", "state", "predecessor_receipt_id", "idempotency_key"}),
    "wake_daemon_lifecycle_receipt": ("wake-daemon-lifecycle-", _COMMON | {"node_id", "harness", "coordinate_digest", "daemon_instance_id", "activation_epoch", "event", "state", "reason_code", "adapter_digest", "plist_digest", "session_digest", "predecessor_receipt_id", "idempotency_key"}),
    "wake_daemon_directory_ownership_record": (
        "wake-daemon-directory-ownership-",
        _COMMON | {"node_id", "harness", "coordinate_digest", "lifecycle_receipt_id",
                   "unit_path", "unit_digest", "created_directories", "idempotency_key"},
    ),
    "codex_binding_repair_receipt": (
        "codex-binding-repair-",
        _COMMON | {"node_id", "coordinate_digest", "acting_session_id", "workspace",
                   "arm_receipt_id", "declared_executable", "old_executable",
                   "old_executable_digest", "new_executable", "new_executable_digest",
                   "provider_banner", "reason", "idempotency_key"},
    ),
    "denial_receipt": ("denial-", _COMMON | {"attempt_id", "claimed_sender", "claimed_recipient", "reason_code"}),
    "liveness_presence": ("presence-", _COMMON | {"node_id", "observed_at", "expires_at", "state"}),
    "message_envelope": ("msg-", _COMMON | {"sender", "recipient", "repo", "sha", "doc", "note", "idempotency_key"}),
    "native_dispatch_launcher_record": ("native-dispatch-launcher-", _COMMON | {
        "message_id", "sender_node_id", "sender_provider", "sender_native_session_id", "session_claim_id"}),
    "ask_question": ("ask-question-", _COMMON | {
        "sender", "recipient", "repo", "sha", "doc", "note",
        "idempotency_key", "acting_session_id",
    }),
    "ask_presentation": ("ask-presentation-", _COMMON | {
        "sender", "recipient", "reply_to", "idempotency_key", "acting_session_id",
    }),
    "ask_answer": ("ask-answer-", _COMMON | {
        "sender", "recipient", "repo", "sha", "doc", "note", "reply_to",
        "idempotency_key", "acting_session_id",
    }),
    "ask_decline": ("ask-decline-", _COMMON | {
        "sender", "recipient", "reply_to", "reason",
        "idempotency_key", "acting_session_id",
    }),
    "ask_timeout": ("ask-timeout-", _COMMON | {
        "reply_to", "observer", "elapsed_ms", "prefix_sha256", "idempotency_key",
    }),
    "delivery_claim": (
        "delivery-claim-",
        _COMMON
        | {
            "sha", "repo_path", "bank", "declared", "artifacts",
            "note_ref", "deadline_seconds",
        },
    ),
    "verification_receipt": (
        "verification-receipt-",
        _COMMON
        | {
            "claim_id", "verifier", "outcome", "reason_code", "remedy",
            "runner_argv", "python_version", "repo_path", "wall_time_seconds",
            "unchecked_scope", "output_sha256", "claim", "measurement",
            "scratch",
        },
    ),
    "journal_checkpoint_state": (
        "journal-checkpoint-state-",
        _COMMON
        | {
            "journal_id", "through_seq", "head_sha256", "byte_length",
            "checkpoint_sha256",
        },
    ),
    "ledger_repair_receipt": (
        "ledger-repair-receipt-",
        _COMMON
        | {
            "ledger", "record_id", "idempotency_key", "original_digest",
            "repaired_digest", "quarantine_path", "quarantine_digest",
            "replaced_inode", "invalidated_followers",
        },
    ),
    "message_retracted": ("ret-", _COMMON | {"retracted_message_id", "worker_session_id", "reason", "author"}),
    "mutual_exclusion_hold": ("hold-", _COMMON | {"resource_id", "holder", "epoch", "acquired_at", "renewed_at", "expires_at", "released_at", "ttl_seconds", "deadline_seconds", "state"}),
    "registry_entry": ("registry-", _COMMON | {"node_id", "role", "state"}),
    "registry_person_record": ("registry-person-", _COMMON | {"node_id", "person"}),
    "node_lease": ("lease-", _COMMON | {"node_id", "workspace", "state"}),
    "provider_switch_receipt": (
        "provider-switch-receipt-",
        _COMMON
        | {
            "node_id", "previous_registry_entry_id", "previous_harness",
            "previous_model", "harness", "model", "registry_entry_id",
        },
    ),
    "fleet_update_started": (
        "fleet-update-started-",
        _COMMON | {"plan_digest", "actor", "consent_receipt_id", "operation", "step_kind", "pre_digest", "post_digest", "step_ordinal", "step_coordinate", "commit_disposition", "step_evidence", "state", "predecessor_receipt_id", "idempotency_key", "owner_review_batch_digest", "reader_consequences", "seat_binding_consequences", "seat_exclusions", "recovery_witness"},
    ),
    "fleet_update_step": (
        "fleet-update-step-",
        _COMMON | {"plan_digest", "actor", "consent_receipt_id", "operation", "step_kind", "pre_digest", "post_digest", "step_ordinal", "step_coordinate", "commit_disposition", "step_evidence", "state", "predecessor_receipt_id", "idempotency_key", "owner_review_batch_digest", "reader_consequences", "seat_binding_consequences", "seat_exclusions"},
    ),
    "fleet_update_completed": (
        "fleet-update-completed-",
        _COMMON | {"plan_digest", "actor", "consent_receipt_id", "operation", "step_kind", "pre_digest", "post_digest", "step_ordinal", "step_coordinate", "commit_disposition", "step_evidence", "state", "predecessor_receipt_id", "idempotency_key", "owner_review_batch_digest", "reader_consequences", "seat_binding_consequences", "seat_exclusions", "step_receipt_ids", "moves", "unchanged", "previous_source_sha", "target_source_sha", "epoch_roll_state", "registry_before_sha256", "registry_after_sha256"},
    ),
    "role_template_write_receipt": (
        "role-template-write-",
        _COMMON | {"operation", "role", "path", "state", "request_sha256",
                   "before_sha256", "after_sha256", "template_sha256",
                   "idempotency_key", "predecessor_receipt_id"},
    ),
    "registry_role_record": (
        "registry-role-",
        _COMMON
        | {
            "node_id", "template_role", "template_version", "template_sha256",
            "answers", "state", "predecessor_role_record_id",
        },
    ),
    "declared_route_receipt": (
        "declared-route-",
        _COMMON | {"from_node", "to_node", "action", "idempotency_key"},
    ),
    "registry_role_transfer": (
        "registry-role-transfer-",
        _COMMON
        | {
            "idempotency_key", "from_node", "to_node",
            "from_role_before", "from_role_after", "to_role_before", "to_role_after",
            "target_role_record_id", "vacated_role_record_id", "state",
        },
    ),
    "lane_spawn_receipt": (
        _kind_prefix("lane_spawn_receipt"),
        _COMMON
        | {
            "profile", "ordinal", "node_id", "actor", "state",
            "failing_step", "artifacts", "compensated",
        },
    ),
    "lane_teardown_receipt": (
        _kind_prefix("lane_teardown_receipt"),
        _COMMON
        | {
            "profile", "ordinal", "node_id", "actor", "state",
            "removed", "retained",
        },
    ),
    "lane_workspace_record": (
        "lane-workspace-",
        _COMMON | {
            "node_id", "row", "path", "repo", "base_sha", "branch", "state",
            "opened_at", "closed_at", "closed_by", "opened_record_id", "why",
        },
    ),
    "wake_cause": ("wake-", _COMMON | {"node_id", "cause", "context_bytes", "wake_count"}),
    "seat_execution": ("seat-execution-", _COMMON | {"node_id", "acting_session_id", "work_item_id", "work_claim_id", "invocation_id", "source_kind", "source_receipt_id", "source_pin", "source_binding", "workspace", "event", "code", "command", "detail", "envelope_id", "idempotency_key"}),
    "work_item": ("work-", _COMMON | {"title", "owner", "artifact_bindings"}),
    "intake_snapshot": (
        "intake-snapshot-",
        _COMMON
        | {
            "source_kind", "source_id", "retrieved_at_testimony",
            "content_digest", "metadata_digest", "payload_path",
            "title", "work_item_id", "idempotency_key",
        },
    ),
    "work_transition": ("transition-", _COMMON | {"work_item_id", "action", "actor", "authority_subject", "authority_epoch", "artifact_bindings"}),
    "work_handoff_record": ("work-handoff-", _COMMON | {"work_item_id", "actor", "work_receipts", "coordinates",
        "supersedes", "runs", "remaining", "statements", "idempotency_key", "request_digest"}),
    "dispatch_revision": ("dispatch-revision-", _COMMON | {"actor", "dispatch_id", "coordinates",
        "supersedes", "idempotency_key", "request_digest", "revision", "recipient", "branch", "brief", "carrier"}),
    "dispatch_return": ("dispatch-return-", _COMMON | {"actor", "dispatch_id", "coordinates",
        "supersedes", "idempotency_key", "request_digest", "artifact", "statement"}),
    "dispatch_close": ("dispatch-close-", _COMMON | {"actor", "dispatch_id", "coordinates",
        "supersedes", "idempotency_key", "request_digest", "closes", "reason"}),
    "work_notification_record": ("work-notification-", _COMMON | {
        "work_item_id", "phase", "transition", "dispatcher", "recipient",
        "transition_id", "envelope_id", "idempotency_key",
    }),
    "capability": ("capability-", _COMMON | {"node_id", "capability", "mode", "scope", "observed_at", "expires_at"}),
    "capability_grant": ("capability-grant-", _COMMON | {"worker_id", "capability_name", "policy_digest", "approval_request_id", "approval_decision_id", "authority_subject", "authority_epoch", "expires_at", "grant_digest"}),
    "capability_revoked": ("capability-revoked-", _COMMON | {"grant_id", "reason_code", "replacement_policy_digest"}),
    "confluence_grant": ("confluence-grant-", _COMMON | {"consumer", "state", "predecessor_receipt_id", "idempotency_key"}),
    "credential_lease_granted": (
        "credential-lease-",
        _COMMON | {
            "attempt_id", "principal", "capability", "secret_alias",
            "ttl_seconds", "expires_at", "authority_epoch",
            "authority_record_id", "capability_set_bound_id",
        },
    ),
    "credential_lease_consumed": (
        "credential-lease-consumed-",
        _COMMON | {"lease_id", "delivery_mode", "consumed_at_testimony"},
    ),
    "credential_lease_revoked": (
        "credential-lease-revoked-",
        _COMMON | {"lease_id", "authority_epoch", "revoked_at_testimony"},
    ),
    "approval_request": ("approval-request-", _COMMON | {"requester", "capability", "scope", "requested_ttl_seconds", "requested_at", "expires_at", "authority_subject", "authority_epoch"}),
    "approval_decision": ("approval-decision-", _COMMON | {"request_id", "decider", "decision", "granted_scope", "granted_ttl_seconds", "reason_code", "decided_at", "expires_at", "authority_subject", "authority_epoch"}),
    "worker_receipt": ("worker-receipt-", _COMMON | {"session_id", "work_item_id", "node_id", "adapter", "transition", "outcome_code", "authority_subject", "authority_epoch", "artifact_bindings"}),
    "worker_refusal": ("worker-refusal-", _COMMON | {"node_id", "adapter", "work_item_id", "reason_code"}),
    "session_adoption": ("adoption-", _COMMON | {"session_id", "mode", "manager_node_id", "lease_subject", "lease_epoch", "lease_expires_at"}),
    "session_release": ("release-", _COMMON | {"session_id", "adoption_id", "manager_node_id", "lease_subject", "lease_epoch"}),
    "bridge_consent": ("bridge-consent-", _COMMON | {"bridge_id", "peer_tenant_id", "actor", "direction", "state", "scope"}),
    "bridge_record": ("bridge-record-", _COMMON | {"bridge_id", "left_tenant_id", "right_tenant_id", "left_consent_id", "right_consent_id", "transport", "scope", "state"}),
    "bridge_forward": ("bridge-forward-", _COMMON | {"bridge_id", "forward_id", "direction", "source_tenant_id", "destination_tenant_id", "sender", "recipient", "repo", "sha", "doc", "note", "source_consent_id", "destination_consent_id", "stamp"}),
    "bridge_denial": ("bridge-denial-", _COMMON | {"bridge_id", "source_tenant_id", "destination_tenant_id", "direction", "reason_code", "stamp"}),
    "gateway_session_ingress": ("gateway-ingress-", _COMMON | {"gateway_version", "session_id", "actor", "workspace", "transport"}),
    "gateway_capability_declaration": ("gateway-capability-", _COMMON | {"gateway_version", "session_id", "capabilities"}),
    "gateway_approval_forward": ("gateway-approval-", _COMMON | {"gateway_version", "session_id", "request_id", "capability", "scope", "state"}),
    "decision_record": ("decision-record-", _COMMON | {"repository", "decision_id", "scope", "statement", "status", "author_authority", "source_artifact_ids", "task_contract_id", "decided_by", "supersedes", "decision_digest"}),
    "segment_opened": ("run-segment-opened-", _COMMON | {"segment_number", "first_global_ordinal", "previous_seal_digest", "max_records", "max_bytes"}),
    "segment_sealed": ("run-segment-sealed-", _COMMON | {"segment_number", "opening_record_id", "last_global_ordinal", "record_count", "byte_length", "segment_sha256", "seal_digest"}),
    "task_contract": ("task-contract-", _COMMON | {"run_id", "item_id", "objective", "non_goals", "areas_to_avoid", "input_hashes", "acceptance_checks", "constraints", "risk_class", "retry_policy", "dependencies", "contract_digest"}),
    "plan_amendment": ("plan-amendment-", _COMMON | {"run_id", "item_id", "task_contract_id", "previous_digest", "replacement_fields", "contract_digest"}),
    "run_spawn_admission_enabled": ("run-spawn-admission-enabled-", _COMMON | {"run_id", "run_admission_binding_id", "admission_digest", "policy_digest", "base_plan", "base_plan_digest", "enabled_at_testimony"}),
    "attempt_spawn_policy_bound": ("attempt-spawn-policy-bound-", _COMMON | {"run_id", "parent_item_id", "parent_attempt_id", "parent_fence_token", "parent_capability_set_bound_id", "adapter", "subagents_mode", "max_children", "max_depth", "child_capability_ceiling", "spawn_budget_ceiling", "workspace_policies", "bound_at_testimony"}),
    "spawn_group_created": ("spawn-group-created-", _COMMON | {"run_id", "parent_item_id", "parent_attempt_id", "parent_fence_token", "parent_spawn_policy_id", "group_key", "max_children", "max_depth", "child_capability_ceiling", "aggregate_budget", "workspace_policy", "deadline", "join_mode", "required_count", "on_late_result", "on_child_failure", "cancel_remaining_after_success"}),
    "spawn_group_aborted": ("spawn-group-aborted-", _COMMON | {"run_id", "spawn_group_id", "parent_attempt_id", "parent_fence_token", "reason_code", "cancel_scope_resolved_id", "operator_id", "authority_subject", "authority_epoch", "capability_record_id", "aborted_at_testimony"}),
    "child_admitted": ("child-admitted-", _COMMON | {"run_id", "spawn_group_id", "plan_amendment_id", "parent_attempt_id", "child_item_id", "child_depth", "task_contract_id", "task_contract_digest", "admission_digest", "capability_ceiling", "budget_allocation", "workspace_policy", "workspace", "admitted_at_testimony"}),
    "run_manifest_fact": (
        "run-manifest-",
        _COMMON | {
            "attempt_id", "run_id", "item_id", "adapter", "harness_version",
            "model_observed", "provider_observed", "capability_set_bound_id",
            "task_contract_id", "task_contract_digest", "policy_digest",
            "tool_set", "workspace_base_commit", "toolchain_fingerprint",
            "budget_allocation", "approvals_consumed", "verification_commands",
            "operator_interventions", "terminal_outcome", "unknown_fields",
            "unknown_sources", "self_reported_fields",
        },
    ),
    "prep_clear_receipt": (
        "prep-clear-",
        _COMMON | {
            "node_id", "workspace", "workspace_map_digest", "acting_session_id",
            "pushed_tip", "workspace_dirty", "unpushed_commit_count",
            "complement", "envelope_id", "envelope_recipient",
            "released_claim_receipt_id", "wake_release_outcome",
            "wake_release_receipt_id", "idempotency_key",
        },
    ),
    "run_environment_observed": (
        "run-environment-observed-",
        _COMMON | {
            "run_id", "item_id", "attempt_id", "adapter", "harness_version",
            "model_observed", "provider_observed", "workspace_base_commit",
            "toolchain_fingerprint", "unknown_fields", "self_reported_fields",
        },
    ),
    "hook_burn_record": (
        "hook-burn-record-",
        _COMMON | {
            "release_id", "hook_command_sha256", "hook_group_index",
            "hooks_path_shape", "invocation_source", "observed_exit_code",
            "observed_effects", "capture_sha256", "unknown_fields",
        },
    ),
    "mcp_integration_pin": (
        "mcp-integration-pin-",
        _COMMON | {
            "integration_id", "server_command", "server_executable_digest",
            "server_config_digest", "transport", "declared_capabilities",
            "tools", "network_posture", "first_seen", "last_verified",
            "pin_state", "unknown_fields",
        },
    ),
    "child_rejected": ("child-rejected-", _COMMON | {"run_id", "spawn_group_id", "plan_amendment_id", "parent_attempt_id", "child_item_id", "reason_code", "evaluated_at_testimony"}),
    "spawn_group_closed": ("spawn-group-closed-", _COMMON | {"run_id", "spawn_group_id", "plan_amendment_id", "parent_attempt_id", "member_item_ids", "accepted_item_ids", "terminal_item_ids", "rejected_item_ids", "join_mode", "required_count", "outcome", "close_reason", "cancel_scope_resolved_id", "closed_at_testimony"}),
    "untracked_descendant": ("untracked-descendant-", _COMMON | {"run_id", "parent_item_id", "parent_attempt_id", "adapter", "provider_descendant_id", "state", "adopted_item_id", "reason_code", "observed_at_testimony"}),
    "descendant_observation_closed": ("descendant-observation-closed-", _COMMON | {"run_id", "parent_item_id", "parent_attempt_id", "parent_fence_token", "attempt_spawn_policy_id", "adapter", "observed_descendant_ids", "closed_at_testimony"}),
    "spawn_late_result_disposition": ("spawn-late-result-disposition-", _COMMON | {"run_id", "spawn_group_id", "child_item_id", "result_record_id", "disposition", "operator_id", "authority_subject", "authority_epoch", "capability_record_id", "decided_at_testimony"}),
    "acceptance_receipt": ("acceptance-receipt-", _COMMON | {"run_id", "item_id", "attempt_id", "contract_digest", "check_ids", "reviewer", "evidence_bindings", "deviations", "result"}),
    "run_created": ("run-created-", _COMMON | {"run_id", "plan_digest", "item_ids", "dependency_edges"}),
    "run_admission_bound": ("run-admission-bound-", _COMMON | {"run_id", "plan_digest", "policy_digest", "max_active_attempts", "workers", "budget_reservations", "items", "admission_digest"}),
    "run_policy_bound": ("run-policy-bound-", _COMMON | {"run_id", "policy_digest"}),
    "worker_pool_bound": ("run-worker-pool-bound-", _COMMON | {"run_id", "worker_ids"}),
    "capability_set_bound": ("capability-set-bound-", _COMMON | {"run_id", "item_id", "attempt_id", "fence_token", "chosen_worker", "policy_digest", "routing_rank", "evaluated_at_testimony", "grant_ledger_high_watermark", "effective_grants", "capability_digest"}),
    "sequencer_epoch": ("sequencer-epoch-", _COMMON | {"epoch", "operation", "sequencer_id", "previous_epoch_record_id", "absence_reason"}),
    "dispatch_decision": ("run-dispatch-decision-", _COMMON | {"run_id", "item_id", "attempt_id", "eligible_workers", "chosen_worker", "capability_digest", "reason_code", "policy_digest", "routing_rank", "scheduler_epoch"}),
    "result_produced": ("run-result-produced-", _COMMON | {"run_id", "item_id", "attempt_id", "dispatch_decision_id", "worker_receipt_ids"}),
    "result_verified": ("run-result-verified-", _COMMON | {"run_id", "item_id", "attempt_id", "result_produced_id", "worker_receipt_ids"}),
    "result_accepted": ("run-result-accepted-", _COMMON | {"run_id", "item_id", "attempt_id", "predecessor_result_id", "acceptance_mode", "acceptance_receipt_id", "worker_receipt_ids"}),
    "run_terminal": ("run-terminal-", _COMMON | {"run_id", "outcome"}),
    "attempt_opened": ("attempt-opened-", _COMMON | {"run_id", "item_id", "attempt_id", "ordinal", "scheduler_epoch", "fence_token", "max_attempts", "backoff"}),
    "attempt_started": ("attempt-started-", _COMMON | {"run_id", "item_id", "attempt_id", "ordinal", "attempt_opened_id", "dispatch_decision_id", "fence_token"}),
    "attempt_terminal": ("attempt-terminal-", _COMMON | {"run_id", "item_id", "attempt_id", "ordinal", "attempt_started_id", "fence_token", "terminal_state", "policy_class", "reason_code", "effect_safety", "retry_disposition", "retry_record_id", "next_attempt_id", "next_ordinal", "retry_delay_ms", "next_scheduler_epoch", "next_fence_token"}),
    "retry_scheduled": ("retry-scheduled-", _COMMON | {"run_id", "item_id", "previous_attempt_id", "attempt_terminal_id", "next_attempt_id", "next_ordinal", "delay_ms", "scheduler_epoch", "next_fence_token"}),
    "retry_exhausted": ("retry-exhausted-", _COMMON | {"run_id", "item_id", "attempt_id", "ordinal", "attempt_terminal_id", "max_attempts", "reason_code"}),
    "cancel_requested": ("cancel-requested-", _COMMON | {"run_id", "scope", "item_id", "requested_by"}),
    "cancel_scope_resolved": ("cancel-scope-resolved-", _COMMON | {"run_id", "cancel_request_id", "scope", "item_id", "item_ids", "attempt_ids"}),
    "attempt_cancelled_before_start": ("attempt-cancelled-before-start-", _COMMON | {"run_id", "item_id", "attempt_id", "attempt_opened_id", "retry_scheduled_id", "fence_token", "cancel_scope_resolved_id", "capability_set_bound_id", "dispatch_decision_id", "reason_code", "cancelled_at_testimony"}),
    "spawn_child_cancelled_without_attempt": ("spawn-child-cancelled-without-attempt-", _COMMON | {"run_id", "spawn_group_id", "plan_amendment_id", "child_item_id", "child_admitted_id", "cancel_scope_resolved_id", "reason_code", "cancelled_at_testimony"}),
    "cancel_observed": ("cancel-observed-", _COMMON | {"run_id", "cancel_scope_resolved_id", "item_id", "attempt_id", "fence_token", "adapter", "cancel_mode"}),
    "cancel_signal_sent": ("cancel-signal-sent-", _COMMON | {"run_id", "cancel_scope_resolved_id", "item_id", "attempt_id", "fence_token", "adapter", "cancel_mode"}),
    "cancel_terminal": ("cancel-terminal-", _COMMON | {"run_id", "cancel_scope_resolved_id", "item_id", "attempt_id", "fence_token", "adapter", "cancel_mode"}),
    "cancel_unconfirmed": ("cancel-unconfirmed-", _COMMON | {"run_id", "cancel_scope_resolved_id", "item_id", "attempt_id", "fence_token", "adapter", "cancel_mode"}),
    "stale_attempt_evidence": ("stale-attempt-evidence-", _COMMON | {"run_id", "item_id", "attempt_id", "worker_receipt_ids", "presented_fence_token", "current_attempt_id", "current_fence_token"}),
    "stale_evidence_adopted": ("stale-evidence-adopted-", _COMMON | {"run_id", "item_id", "stale_evidence_id", "current_attempt_id", "current_fence_token", "operator_id", "authority_subject", "authority_epoch", "capability_record_id"}),
    "attempt_harness_session_bound": ("attempt-harness-session-bound-", _COMMON | {"run_id", "item_id", "attempt_id", "fence_token", "claim_id", "lease_id", "worker_session_id", "harness_segments"}),
    "supervisor_orphaned": ("supervisor-orphaned-", _COMMON | {"run_id", "item_id", "attempt_id", "claim_id", "lease_id", "worker_session_id", "supervisor_id", "orphan_class", "authority_subject", "authority_epoch", "capability_record_id"}),
    "attempt_suspended_for_approval": ("attempt-suspended-approval-", _COMMON | {"run_id", "item_id", "attempt_id", "attempt_started_id", "fence_token", "adapter", "approval_request_id", "exact_action_digest", "requested_scope", "resume_mode", "provider_session_or_thread_id", "workspace", "workspace_checkpoint", "execution_authority_subject", "execution_authority_holder", "authority_epoch_at_request", "approval_expiry"}),
    "approval_consumed_for_resume": ("approval-consumed-resume-", _COMMON | {"run_id", "item_id", "attempt_id", "fence_token", "attempt_suspended_id", "approval_request_id", "approval_decision_id", "exact_action_digest", "requested_scope", "resume_mode", "provider_session_or_thread_id", "workspace", "workspace_checkpoint", "resume_authority_subject", "resume_authority_holder", "resume_authority_epoch", "consumed_at_testimony"}),
    "thread_attachment_registered": ("thread-attachment-", _COMMON | {"provider", "provider_thread_id", "subject_kind", "work_item_id", "registered_by", "registered_at_testimony"}),
    "thread_observation_recorded": ("thread-observation-", _COMMON | {"attachment_id", "provider", "provider_thread_id", "provider_status", "active_flags", "provider_updated_at", "attention", "observation_outcome", "observation_reason", "observation_digest", "observed_at_testimony"}),
    "thread_attachment_detached": ("thread-attachment-detached-", _COMMON | {"attachment_id", "provider", "provider_thread_id", "detached_by", "detached_at_testimony"}),
    "timing_receipt": ("timing-", _COMMON | {"command", "argv_digest", "node_id", "started_at", "wall_seconds", "cpu_seconds", "outcome", "refusal_code"}),
    **_EFFECT_SPECS,
    **ADHOC_SPECS,
    **NEEDS_SPECS,
    **TERRITORY_SPECS,
    **INBOUND_HOLD_SPECS,
    **T3_DISPATCH_SPECS,
    EXTENDED_CHILD_LINK_KIND: EXTENDED_CHILD_LINK_SPEC,
    WORK_LINK_KIND: WORK_LINK_SPEC,
}


def _message_envelope_field_shapes(fields: FrozenSet[str]) -> tuple[FrozenSet[str], ...]:
    legacy = (
        fields,
        fields | {"reply_to"},
        fields | {"attempt_binding"},
        fields | {"worker_session_id"},
        fields | {"reply_to", "attempt_binding"},
        fields | {"reply_to", "worker_session_id"},
        fields | {"attempt_binding", "worker_session_id"},
        fields | {"reply_to", "attempt_binding", "worker_session_id"},
    )
    addressed = legacy + tuple(shape | {"address_preview"} for shape in legacy)
    return addressed + tuple(shape | {"message_class"} for shape in addressed)


# Reuse the original ordered alternatives only while the native field object
# is unchanged. A rebound spec retains the original per-call construction.
_MESSAGE_ENVELOPE_FIELDS = _SPECS["message_envelope"][1]
_MESSAGE_ENVELOPE_FIELD_SHAPES = _message_envelope_field_shapes(_MESSAGE_ENVELOPE_FIELDS)


_V1_FIELDS: Mapping[str, FrozenSet[str]] = {
    "registry_role_record": _COMMON | {
        "node_id", "state", "predecessor_role_record_id", "idempotency_key",
    },
    "epoch_carry_verification": (_SPECS["epoch_carry_verification"][1] - {"carried_envelopes"})
    | {"envelope_count"},
    "delivery_receipt": _SPECS["delivery_receipt"][1] | {"claude_inbox"},
    "timing_receipt": _SPECS["timing_receipt"][1],
    "run_manifest_fact": _SPECS["run_manifest_fact"][1],
    "hook_burn_record": _SPECS["hook_burn_record"][1],
    "mcp_integration_pin": _SPECS["mcp_integration_pin"][1],
    "bus_epoch_roll_receipt": _SPECS["bus_epoch_roll_receipt"][1],
    "bus_epoch_recovery_receipt": _SPECS["bus_epoch_recovery_receipt"][1],
    "tide_policy_record": _SPECS["tide_policy_record"][1],
    "tide_receipt": _SPECS["tide_receipt"][1],
    "ack_receipt": _SPECS["ack_receipt"][1]
    | {
        "acting_session_id",
        "node_lease_id",
        "node_lease_state_at_ack",
        "node_lease_expires_at",
    },
    "approval_request": _SPECS["approval_request"][1] | {"exact_action_digest"},
    "approval_decision": _SPECS["approval_decision"][1] | {"exact_action_digest"},
    "credential_lease_granted": _SPECS["credential_lease_granted"][1],
    "credential_lease_consumed": _SPECS["credential_lease_consumed"][1],
    "credential_lease_revoked": _SPECS["credential_lease_revoked"][1],
    "plan_amendment": _COMMON | {"run_id", "spawn_group_id", "parent_item_id", "parent_attempt_id", "parent_spawn_policy_id", "previous_plan_digest", "previous_admission_digest", "policy_digest", "children", "dependency_edges", "plan_digest", "admission_digest"},
    "cancel_requested": _COMMON | {"run_id", "scope", "item_id", "item_ids", "spawn_group_id", "requested_by"},
    "cancel_scope_resolved": _COMMON | {"run_id", "cancel_request_id", "scope", "item_id", "item_ids", "attempt_ids"},
    "result_accepted": _SPECS["result_accepted"][1] | {
        "effect_operation_ids", "effect_ledger_high_watermark",
        "effect_evidence_digest",
    },
    "thread_attachment_registered": _SPECS["thread_attachment_registered"][1],
    "thread_observation_recorded": _SPECS["thread_observation_recorded"][1],
    "thread_attachment_detached": _SPECS["thread_attachment_detached"][1],
    "wake_daemon_lifecycle_receipt": _SPECS["wake_daemon_lifecycle_receipt"][1]
    | {"exception_type", "exception_message"},
    **{kind: fields for kind, (_, fields) in _EFFECT_SPECS.items()},
}

TASK3_CANCELLATION_KINDS = frozenset({
    "attempt_cancelled_before_start",
    "spawn_child_cancelled_without_attempt",
})

SPAWN_GROUP_KINDS = frozenset({
    "run_spawn_admission_enabled",
    "attempt_spawn_policy_bound",
    "spawn_group_created",
    "spawn_group_aborted",
    "child_admitted",
    "child_rejected",
    "spawn_group_closed",
    "untracked_descendant",
    "descendant_observation_closed",
    "spawn_late_result_disposition",
})

THREAD_OBSERVATION_KINDS = frozenset({
    "thread_attachment_registered",
    "thread_observation_recorded",
    "thread_attachment_detached",
})

# These versions share the generic nonzero-version admission below. Other
# validators can still require a particular version or a version-specific shape.
_NONZERO_RECORD_VERSIONS = dict.fromkeys({
    "hold_receipt", "stop_hold_receipt", "send_readiness_observation",
    "seat_execution", "cursor_presentation_receipt", "consumption_receipt",
    "delivery_receipt", "epoch_carry_verification", "seat_board_receipt",
    "seat_migration_receipt", "retired_home_disarm_receipt",
    "role_template_write_receipt", "ack_receipt", "approval_request",
    "approval_decision", "approval_consumed_for_resume",
    "attempt_harness_session_bound", "attempt_suspended_for_approval",
    "bus_epoch_roll_receipt", "capability_grant", "capability_revoked",
    "capability_set_bound", "credential_lease_granted", "credential_lease_consumed",
    "credential_lease_revoked", "confluence_grant", "timing_receipt",
    "dispatch_decision", "hook_burn_record", "mcp_integration_pin",
    "result_accepted", "run_admission_bound", "run_manifest_fact",
    "segment_opened", "segment_sealed", "sequencer_epoch", "plan_amendment",
    "cancel_requested", "cancel_scope_resolved", "wake_attempt_receipt",
    "codex_wait_consent_receipt", "codex_wait_session_receipt",
    "codex_wait_exhaustion_receipt", "wake_waiter_exit_receipt", "prep_clear_receipt",
    "tide_policy_record", "tide_receipt", "wake_daemon_lifecycle_receipt",
    "ledger_repair_receipt", "fleet_update_started", "fleet_update_step",
    "fleet_update_completed",
} | SPAWN_GROUP_KINDS | TASK3_CANCELLATION_KINDS | EFFECT_KINDS, (1,))
_NONZERO_RECORD_VERSIONS.update({
    **dict.fromkeys(THREAD_OBSERVATION_KINDS, (1, 2)),
    "work_item": (1, 2),
    "seat_teardown_receipt": (1, 2, 3),
    "wake_daemon_consent_receipt": (1, 2),
    "wake_hold_receipt": (1, 2, 3, 4),
})
_SPECIAL_V1_RECORD_KINDS = frozenset({
    "registry_person_record", "registry_role_record", "work_handoff_record",
    "dispatch_revision", "dispatch_return", "dispatch_close", "fleet_presence_receipt",
    "native_dispatch_launcher_record", "wake_daemon_directory_ownership_record",
    "codex_binding_repair_receipt", "epoch_history_commit", "bus_epoch_recovery_receipt",
    "declared_route_receipt",
}) | NEEDS_KINDS | TERRITORY_KINDS | INBOUND_HOLD_KINDS | QUIET_KINDS | ASK_RECORD_KINDS | T3_DISPATCH_KINDS | {WORK_LINK_KIND, EXTENDED_CHILD_LINK_KIND}


def is_newer_record_version(kind: str, version: object) -> bool:
    """Compare an integer stamp to the newest version this reader knows for the kind."""
    if type(version) is not int or version <= 0:
        return False
    versions = _NONZERO_RECORD_VERSIONS.get(kind) or ADHOC_RECORD_VERSIONS.get(kind)
    if versions is not None:
        return version > versions[-1]
    return version > (1 if kind in _SPECIAL_V1_RECORD_KINDS else 0)


def _json_integer(value: object) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None

WORKER_OUTCOME_CODES = frozenset({
    "adapter_error",
    "adapter_malformed_output",
    "approval_required_unattended",
    "artifact_ambiguous",
    "artifact_missing",
    "authority_expired_mid_claim",
    "authority_deadline_unavailable",
    "authority_state_unavailable",
    "credential_network_boundary_unruled",
    "effect_context_hook_missing",
    "effect_worker_isolation_unavailable",
    "git_finalize_failed",
    "process_cancelled",
    "process_died",
    "process_start_failed",
    "process_timeout",
    "spawn_context_hook_missing",
    "spawn_observation_controller_missing",
    "protocol_error",
    "turn_failed",
    "worker_authority_changed",
    "workspace_invalid",
    "workspace_mapping_missing",
})
WORKER_REFUSAL_CODES = frozenset({
    "authority_state_unavailable",
    "consumption_state_unavailable",
    "worker_adapter_absent",
    "worker_authority_changed",
    "worker_authority_ambiguous",
    "worker_authority_missing",
    "worker_claim_lost",
    "worker_node_inactive",
    "worker_work_blocked",
    "worker_work_absent",
    "worker_workspace_missing",
})


def validate_role(value: object, *, integrity: bool = False) -> str:
    """Validate the one durable registry-role lexical boundary."""

    error = IntegrityFailure if integrity else ProtocolRefusal

    def refuse(code: str, detail: str, remedy: Any = None) -> None:
        raise error(code, detail) if error is IntegrityFailure else ProtocolRefusal(
            code, detail, remedy=remedy
        )

    _bounded_string(value, 1, 64, "role", refuse)
    return value


def wake_hold_decision_digest(record: Mapping[str, object]) -> str:
    """Digest normalized wake-hold semantics, excluding physical id and time."""

    fields = (
        "recipient", "worker_session_id", "idempotency_key", "limit", "item_ids",
        "event_prefix_digest", "delivery_prefix_digest", "acknowledgment_prefix_digest",
    )
    payload = {field: record[field] for field in fields}
    if record.get("schema_version") in {2, 4} and "selection_reason" in record:
        payload["selection_reason"] = record["selection_reason"]
    if record.get("schema_version") == 4:
        payload["inbound_hold_mask"] = record["inbound_hold_mask"]
    limit = _json_integer(payload["limit"])
    if limit is not None:
        payload["limit"] = limit
    encoded = json.dumps(
        payload, ensure_ascii=False, allow_nan=False, sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(_WAKE_HOLD_DECISION_PREIMAGE + encoded).hexdigest()


def epoch_carry_verification_digest(carried_envelopes: object) -> str:
    """Commit the canonical sorted carried-envelope inventory, including emptiness."""
    encoded = json.dumps(carried_envelopes, ensure_ascii=False, allow_nan=False,
        sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(b"floati-epoch-carry-verification-v0\0" + encoded).hexdigest()


def _validate_ask_record(record: Mapping[str, Any], refuse: Any, ident: Any, integer: Any) -> None:
    """Closed field contract for one local ask record."""

    kind = record["kind"]
    if kind != "ask_timeout":
        ident("sender")
        ident("recipient")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        _bounded_string(record["acting_session_id"], 1, 128, "acting_session_id", refuse)
    if kind in {"ask_question", "ask_answer"}:
        _repository(record["repo"], refuse)
        _git_sha(record["sha"], refuse)
        _repository_document(record["doc"], refuse)
        _bounded_note(record["note"], refuse)
        if not str(record["note"]).strip():
            refuse("note_empty", "note is empty")
    if kind != "ask_question":
        _record_ref(record["reply_to"], "ask-question-", "reply_to", refuse)
    if kind == "ask_decline":
        _bounded_string(record["reason"], 1, 1024, "reason", refuse)
    if kind == "ask_timeout":
        ident("observer")
        integer("elapsed_ms", 0, 2**31 - 1)
        _sha256(record["prefix_sha256"], "prefix_sha256", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)


def validate_record(record: Any, expected_tenant: str, allowed_kinds: FrozenSet[str], *, integrity: bool) -> Dict[str, Any]:
    error = IntegrityFailure if integrity else ProtocolRefusal

    def refuse(code: str, detail: str, remedy: Any = None) -> None:
        raise error(code, detail) if error is IntegrityFailure else ProtocolRefusal(
            code, detail, remedy=remedy
        )

    record, kind, chain = _record_envelope(record, allowed_kinds, refuse)
    return _validate_record_kind(record, kind, chain, expected_tenant, integrity, refuse)


def _record_envelope(
    record: Any,
    allowed_kinds: FrozenSet[str],
    refuse: Callable[..., None],
) -> tuple[Dict[str, Any], str, Optional[Dict[str, object]]]:
    if not isinstance(record, dict):
        refuse("record_not_object", "each durable record must be an object")
    chain_fields = frozenset({"seq", "prev"})
    present_chain_fields = frozenset(record) & chain_fields
    chain: Optional[Dict[str, object]] = None
    if present_chain_fields:
        if present_chain_fields != chain_fields:
            refuse(
                "journal_chain_fields_invalid",
                "chained records must carry seq and prev together",
            )
        seq = record.get("seq")
        prev = record.get("prev")
        if not isinstance(seq, int) or isinstance(seq, bool) or not 1 <= seq <= 2**63 - 1:
            refuse("journal_seq_invalid", "journal seq is outside its v-next bounds")
        if not isinstance(prev, str) or re.fullmatch(r"[0-9a-f]{64}", prev) is None:
            refuse("journal_prev_invalid", "journal prev must be a lowercase SHA-256 digest")
        chain = {"seq": seq, "prev": prev}
        record = {
            key: value for key, value in record.items() if key not in chain_fields
        }
    kind = record.get("kind")
    if not isinstance(kind, str) or kind not in allowed_kinds or kind not in _SPECS:
        refuse("record_kind_invalid", "record kind is not permitted by this ledger")
    return record, kind, chain


def _validate_record_kind(
    record: Dict[str, Any],
    kind: str,
    chain: Optional[Dict[str, object]],
    expected_tenant: str,
    integrity: bool,
    refuse: Callable[..., None],
) -> Dict[str, Any]:
    if kind in ADHOC_KINDS:
        validated = validate_adhoc_record(record, expected_tenant, refuse)
        if chain is not None:
            validated.update(chain)
        return validated
    if kind in NEEDS_KINDS:
        validated = validate_needs_record(record, expected_tenant, refuse)
        if chain is not None:
            validated.update(chain)
        return validated
    if kind in TERRITORY_KINDS:
        return validate_territory_record(record, expected_tenant, refuse)
    if kind in T3_DISPATCH_KINDS:
        return validate_t3_dispatch(record, expected_tenant, refuse)
    if kind == EXTENDED_CHILD_LINK_KIND:
        return validate_extended_child_link(record, expected_tenant, refuse)
    if kind == WORK_LINK_KIND:
        return validate_work_link(record, expected_tenant, refuse)
    if kind in INBOUND_HOLD_KINDS:
        return validate_inbound_hold_record(record, expected_tenant, refuse)
    prefix, version, normalized_version = _validate_record_fields(
        record, kind, expected_tenant, refuse
    )
    record, normalized_version = _normalize_record_version(record, kind, normalized_version, refuse)
    _validate_record_version(record, kind, version, normalized_version, chain, refuse)
    if record["tenant_id"] != expected_tenant:
        refuse("tenant_mismatch", "record tenant does not match the selected root")
    if not _identifier(record["tenant_id"]):
        refuse("tenant_invalid", "tenant identifier is invalid")
    if not isinstance(record["id"], str) or re.fullmatch(re.escape(prefix) + _UUID7, record["id"]) is None:
        refuse("record_id_invalid", "record id must use the kind's UUIDv7 prefix")
    _timestamp_value(record["timestamp"], "timestamp", refuse)
    _validate_shared_record_payload(record, kind, refuse)
    checks = _RecordChecks(record, kind, normalized_version, integrity, expected_tenant, refuse)
    validator_name = _RECORD_PAYLOAD_VALIDATORS.get(kind, _validate_remaining_record_payload.__name__)
    globals()[validator_name](checks)
    if kind in ASK_RECORD_KINDS:
        _validate_ask_record(record, refuse, checks.ident, checks.integer)
    if chain is not None:
        record = dict(record, **chain)
    return record


def _validate_record_fields(
    record: Dict[str, Any],
    kind: str,
    expected_tenant: str,
    refuse: Callable[..., None],
) -> tuple[str, object, Optional[int]]:
    prefix, fields = _SPECS[kind]
    # A later dispatch version can change its fields. The compatible reader
    # checks the stable envelope before projecting an unsupported-version row.
    version = record.get("schema_version")
    if (kind in {"dispatch_revision", "dispatch_return", "dispatch_close"}
            and type(version) is int and version > 1):
        refuse("schema_version_invalid", "dispatch records require integer version one")
    normalized_version = _json_integer(record.get("schema_version"))
    if kind in _V1_FIELDS and normalized_version == 1:
        fields = _V1_FIELDS[kind]
    actual_fields = frozenset(record)
    valid_fields = actual_fields == fields
    if kind == "seat_teardown_receipt" and normalized_version in {2, 3}:
        expected = (
            fields - {"event_cutoff_ids", "ack_receipt_ids", "wake_cutoff_ids"}
            | {"event_cutoff", "wake_cutoff", "ack_scope_count"}
        )
        if normalized_version == 3:
            expected |= {"inbound_hold_cutoff"}
        valid_fields = actual_fields == expected
    if kind == "message_envelope":
        valid_fields = actual_fields in (
            _MESSAGE_ENVELOPE_FIELD_SHAPES if fields is _MESSAGE_ENVELOPE_FIELDS
            else _message_envelope_field_shapes(fields)
        )
    if kind == "ask_question":
        valid_fields = actual_fields in (fields, fields | {"address_preview"})
    if kind in {"message_envelope", "ask_question"} and "address_preview" in record:
        from .addressing import validate_preview
        preview = record["address_preview"]
        if kind == "ask_question" and isinstance(preview, dict) and preview.get("preview_version") in (2, 3):
            from .role_addressing import validate_role_preview
            validate_role_preview(preview, refuse)
        else:
            validate_preview(preview, refuse)
        if (preview["tenant_id"] != expected_tenant or preview["sender"] != record.get("sender")
                or record.get("recipient") not in preview["recipients"]):
            refuse("address_preview_invalid", "envelope parties differ from the recipient preview")
    if kind == "denial_receipt":
        valid_fields = actual_fields in (fields, fields | {"detail"})
    if kind == "seat_board_receipt":
        valid_fields = actual_fields in (fields, fields | {"message_progress"})
    if kind == "delivery_receipt":
        valid_fields = actual_fields in (fields, fields | {"bridge_publication"})
    if kind == "wake_hold_receipt" and normalized_version == 2:
        valid_fields = actual_fields == fields | {"selection_reason"}
    if kind == "wake_hold_receipt" and normalized_version == 3:
        valid_fields = actual_fields in (
            fields | {"carried_from"}, fields | {"carried_from", "selection_reason"})
    if kind == "wake_hold_receipt" and normalized_version == 4:
        valid_fields = actual_fields in (
            fields | {"inbound_hold_mask"}, fields | {"inbound_hold_mask", "selection_reason"})
    if kind == "bus_epoch_roll_receipt":
        valid_fields = actual_fields in (fields, fields | {"automatic"})
    if kind == "ack_receipt" and normalized_version == 1:
        valid_fields = actual_fields in (
            _SPECS["ack_receipt"][1] | {"acting_session_id"},
            _V1_FIELDS["ack_receipt"],
        )
    if kind == "wake_daemon_consent_receipt" and normalized_version == 2:
        # WD-4: consent schema v2 adds idle_retire_days and nothing else;
        # v0/v1 rows keep the exact pre-WD-4 shape.
        valid_fields = actual_fields == (
            _SPECS["wake_daemon_consent_receipt"][1] | {"idle_retire_days"}
        )
    if kind == "wake_daemon_lifecycle_receipt":
        # SKEW-2-F1: cycle_exception receipts carry the exception's type and
        # one bounded message beside the fixed reason_code; every other
        # lifecycle receipt keeps the exact pre-existing shape. The daemon
        # record's schema_version tracks the harness (WD-R2), not this
        # receipt shape, so both shapes are read under either stamp.
        valid_fields = actual_fields in (
            _SPECS["wake_daemon_lifecycle_receipt"][1],
            _V1_FIELDS["wake_daemon_lifecycle_receipt"],
        )
    if kind == "run_created":
        valid_fields = actual_fields in (fields, fields | {"policy_digest"})
    if kind == "task_contract":
        valid_fields = actual_fields in (fields, fields | {"repository"})
    if kind == "work_item":
        if type(record.get("schema_version")) is int and record["schema_version"] == 2:
            valid_fields = fields | {"workspace", "adhoc_binding"} <= actual_fields <= fields | {"workspace", "adhoc_binding", "needs"}
        else:
            valid_fields = fields <= actual_fields <= fields | {"workspace", "needs", "car_binding"}
    if kind == "node_lease":
        valid_fields = actual_fields in (
            fields | {"expires_at"},
            fields | {"predecessor_lease_id"},
        )
    if kind == "dispatch_decision" and record.get("schema_version") == 1:
        valid_fields = actual_fields in (
            fields | {"capability_set_bound_id"},
            fields | {"capability_set_bound_id", "adapter", "attempt_spawn_policy_id"},
        )
    if (
        kind == "thread_attachment_registered"
        and record.get("subject_kind") == "attempt"
    ):
        valid_fields = actual_fields == fields | {"run_id", "attempt_id"}
    if kind == "thread_attachment_registered" and normalized_version == 2:
        valid_fields = actual_fields == fields | {
            "adhoc_profile_id", "adhoc_dispatch_id", "native_receipt_id"}
    if kind == "codex_wait_session_receipt":
        # BL-11: the stable launcher never moves; BL-13 adds the optional
        # supersession evidence to a takeover receipt only.
        valid_fields = actual_fields in (fields, fields | {"claim_superseded_dead"})
    if kind == "wake_waiter_exit_receipt":
        valid_fields = actual_fields in (fields, fields | {"integrity_failure"})
    if kind == "stop_hold_receipt":
        valid_fields = actual_fields in (fields, fields | {"holder_pid", "process_start_epoch"})
    if not valid_fields:
        refuse("record_fields_invalid", f"{kind} fields do not match the exact record contract")
    return prefix, version, normalized_version


def _normalize_record_version(
    record: Dict[str, Any],
    kind: str,
    normalized_version: Optional[int],
    refuse: Callable[..., None],
) -> tuple[Dict[str, Any], Optional[int]]:
    if kind in _V1_FIELDS and normalized_version == 1:
        normalized = dict(record, schema_version=1)
        integer_fields = []
        if kind in {"approval_request", "approval_decision"}:
            integer_fields.append("authority_epoch")
        if kind == "approval_request":
            integer_fields.append("requested_ttl_seconds")
        elif kind == "approval_decision" and record["granted_ttl_seconds"] is not None:
            integer_fields.append("granted_ttl_seconds")
        elif kind == "result_accepted":
            integer_fields.append("effect_ledger_high_watermark")
        elif kind == "credential_lease_granted":
            integer_fields.extend(("ttl_seconds", "authority_epoch"))
        elif kind == "credential_lease_revoked":
            integer_fields.append("authority_epoch")
        for field in integer_fields:
            integer_value = _json_integer(record[field])
            if integer_value is not None:
                normalized[field] = integer_value
        record = normalized
    if kind in SPAWN_GROUP_KINDS and normalized_version == 1:
        normalized = deepcopy(dict(record, schema_version=1))
        integer_fields = {
            "attempt_spawn_policy_bound": ("max_children", "max_depth"),
            "spawn_group_created": ("max_children", "max_depth", "required_count"),
            "spawn_group_aborted": ("authority_epoch",),
            "child_admitted": ("child_depth",),
            "spawn_late_result_disposition": ("authority_epoch",),
        }.get(kind, ())
        for field in integer_fields:
            if normalized[field] is None:
                continue
            integer_value = _json_integer(normalized[field])
            if integer_value is not None:
                normalized[field] = integer_value
        for field in ("aggregate_budget", "spawn_budget_ceiling", "budget_allocation"):
            if field in normalized and isinstance(normalized[field], list):
                normalized[field] = _normalized_budget_rows(normalized[field])
        record = normalized
    if kind == "run_manifest_fact" and normalized_version == 1:
        normalized = deepcopy(dict(record, schema_version=1))
        if isinstance(normalized.get("budget_allocation"), list):
            normalized["budget_allocation"] = _normalized_budget_rows(
                normalized["budget_allocation"]
            )
        record = normalized
    if kind == "plan_amendment" and normalized_version == 1:
        normalized = deepcopy(dict(record, schema_version=1))
        if isinstance(normalized.get("children"), list):
            for child in normalized["children"]:
                if not isinstance(child, dict):
                    continue
                depth = _json_integer(child.get("depth"))
                if depth is not None:
                    child["depth"] = depth
                if isinstance(child.get("budget_allocation"), list):
                    child["budget_allocation"] = _normalized_budget_rows(child["budget_allocation"])
        record = normalized
    if kind in {"attempt_suspended_for_approval", "approval_consumed_for_resume"} and normalized_version == 1:
        epoch_field = (
            "authority_epoch_at_request"
            if kind == "attempt_suspended_for_approval"
            else "resume_authority_epoch"
        )
        normalized_epoch = _json_integer(record[epoch_field])
        record = dict(record, schema_version=1)
        if normalized_epoch is not None:
            record[epoch_field] = normalized_epoch
    if kind in EFFECT_KINDS and normalized_version == 1:
        normalized = deepcopy(dict(record, schema_version=1))
        for field in ("budget_claim", "measured_spend"):
            if isinstance(normalized.get(field), list):
                normalized[field] = _normalized_effect_budget_rows(normalized[field])
        record = normalized
    if kind == "sequencer_epoch":
        normalized_version = _json_integer(record["schema_version"])
        if normalized_version != 1:
            refuse("schema_version_invalid", "sequencer_epoch must use integer version one")
        normalized_epoch = _json_integer(record["epoch"])
        if normalized_epoch is None or not 1 <= normalized_epoch <= 2**63 - 1:
            refuse("epoch_invalid", "epoch is outside its v0 integer bounds")
        record = dict(
            record,
            schema_version=normalized_version,
            epoch=normalized_epoch,
        )
    return record, normalized_version


def _validate_record_version(
    record: Dict[str, Any],
    kind: str,
    version: object,
    normalized_version: Optional[int],
    chain: Optional[Dict[str, object]],
    refuse: Callable[..., None],
) -> None:
    version_stamp = record["schema_version"]
    is_v1_record = (
        isinstance(version_stamp, int)
        and not isinstance(version_stamp, bool)
        and version_stamp in _NONZERO_RECORD_VERSIONS.get(kind, ())
    )
    if kind in QUIET_KINDS:
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "quiet window records require integer version one")
        is_v1_record = True
    if kind == "registry_person_record":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "registry person records require integer version one")
        is_v1_record = True
    if kind == "work_handoff_record":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "work handoffs require integer version one")
        is_v1_record = True
    if kind in {"dispatch_revision", "dispatch_return", "dispatch_close"}:
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "dispatch records require integer version one")
        is_v1_record = True
    if kind == "fleet_presence_receipt":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "Fleet presence receipts require version one.")
        is_v1_record = True
    if kind == "native_dispatch_launcher_record":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "launcher testimony requires integer version one")
        is_v1_record = True
    if kind == "wake_daemon_directory_ownership_record":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "directory ownership records require integer version one")
        is_v1_record = True
    if kind == "codex_binding_repair_receipt":
        if type(record["schema_version"]) is not int or record["schema_version"] != 1:
            refuse("schema_version_invalid", "Codex binding repair receipts require integer version one")
        is_v1_record = True
    if kind == "epoch_history_commit":
        if normalized_version != 1 or chain is not None:
            refuse("schema_version_invalid", "history commits require unchained integer version one")
        is_v1_record = True
    if kind in {"segment_opened", "segment_sealed"} and (
        record["schema_version"] != 1 or isinstance(record["schema_version"], bool)
    ):
        refuse("schema_version_invalid", "schema_version must be integer one")
    if kind == "consumption_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "consumption receipts require integer version one")
    if kind == "cursor_presentation_receipt" and (
        not isinstance(record["schema_version"], int)
        or isinstance(record["schema_version"], bool)
        or record["schema_version"] != 1
    ):
        refuse("schema_version_invalid", "presentation receipts require integer version one")
    if kind in {"run_admission_bound", "sequencer_epoch"} and (
        record["schema_version"] != 1 or isinstance(record["schema_version"], bool)
    ):
        refuse("schema_version_invalid", f"{kind} must use integer version one")
    if kind == "role_template_write_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "role template writes require schema version 1")
    if kind == "run_manifest_fact" and normalized_version != 1:
        refuse("schema_version_invalid", "run manifests require schema version 1")
    if kind == "mcp_integration_pin" and normalized_version != 1:
        refuse("schema_version_invalid", "MCP integration pins require schema version 1")
    if kind == "hook_burn_record" and normalized_version != 1:
        refuse("schema_version_invalid", "hook burn records require schema version 1")
    if kind in {"attempt_suspended_for_approval", "approval_consumed_for_resume"} and normalized_version != 1:
        refuse("schema_version_invalid", f"{kind} must use integer version one")
    if kind in {
        "credential_lease_granted", "credential_lease_consumed",
        "credential_lease_revoked",
    } and normalized_version != 1:
        refuse("schema_version_invalid", "credential lease records require schema version 1")
    if kind in SPAWN_GROUP_KINDS and normalized_version != 1:
        refuse("schema_version_invalid", f"{kind} must use integer version one")
    if kind in TASK3_CANCELLATION_KINDS and normalized_version != 1:
        refuse("schema_version_invalid", f"{kind} must use integer version one")
    if kind in EFFECT_KINDS and normalized_version != 1:
        refuse("schema_version_invalid", "effect records require schema version 1")
    if kind in THREAD_OBSERVATION_KINDS and normalized_version not in {1, 2}:
        refuse("schema_version_invalid", "thread observation records require schema version 1 or 2")
    if kind == "wake_hold_receipt" and normalized_version not in {1, 2, 3, 4}:
        refuse("schema_version_invalid", "wake hold receipts require schema version 1, 2, 3 or 4")
    if kind == "wake_attempt_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "wake attempt receipts require schema version 1")
    if kind in {"codex_wait_consent_receipt", "codex_wait_session_receipt", "codex_wait_exhaustion_receipt", "wake_waiter_exit_receipt"} and normalized_version != 1:
        refuse("schema_version_invalid", "Codex wait receipts require schema version 1")
    if kind in {"fleet_update_started", "fleet_update_step", "fleet_update_completed"} and normalized_version != 1:
        refuse("schema_version_invalid", "fleet update receipts require schema version 1")
    if kind == "ledger_repair_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "ledger repair receipts require schema version 1")
    if kind == "bus_epoch_recovery_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "bus epoch recovery receipts require schema version 1")
    if kind == "bus_epoch_roll_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "bus epoch roll receipts require schema version 1")
    if kind == "prep_clear_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "prep-clear receipts require schema version 1")
    if kind == "timing_receipt" and normalized_version != 1:
        refuse("schema_version_invalid", "timing receipts require schema version 1")
    if kind == "bus_epoch_recovery_receipt":
        is_v1_record = True
    # WD-4: consent schema v2 (idle_retire_days) is the one legal non-zero
    # stamp on this kind; v0/v1 rows are unchanged.
    is_consent_v2 = (
        kind == "wake_daemon_consent_receipt" and normalized_version == 2
    )
    is_teardown_v2 = (
        kind == "seat_teardown_receipt" and normalized_version in {2, 3}
    )
    is_ask_v1 = (
        kind in ASK_RECORD_KINDS
        and isinstance(record["schema_version"], int)
        and not isinstance(record["schema_version"], bool)
        and record["schema_version"] == 1
    )
    if kind == "declared_route_receipt":
        if type(version) is not int or version != 1:
            refuse("schema_version_invalid", "declared route receipts require integer version one")
        is_v1_record = True
    if kind == "registry_role_record" and type(version) is int and version == 1:
        is_v1_record = True
    if kind in ASK_RECORD_KINDS and not is_ask_v1:
        refuse("schema_version_invalid", "ask records require integer version one")
    if (
        not is_v1_record
        and not is_consent_v2
        and not is_teardown_v2
        and not is_ask_v1
        and kind not in {"segment_opened", "segment_sealed"}
        and (
            record["schema_version"] != 0
            or isinstance(record["schema_version"], bool)
        )
    ):
        refuse("schema_version_invalid", "schema_version must be integer zero")


def _validate_shared_record_payload(
    record: Dict[str, Any], kind: str, refuse: Callable[..., None],
) -> None:
    if kind == "hold_receipt":
        HoldReceipt.validate_authoring(record, refuse)
    if kind in QUIET_KINDS:
        _validate_quiet(record, refuse)
    if kind == "fleet_presence_receipt":
        if not _identifier(record["actor"]) or not _identifier(record["idempotency_key"]):
            refuse("fleet_presence_identity_invalid", "Fleet presence requires an actor and an idempotency key.")
        if record["mode"] not in ("AWAY", "PRESENT"):
            refuse("fleet_presence_mode_invalid", "Fleet presence must be AWAY or PRESENT.")
        if record["since"] != record["timestamp"]:
            refuse("fleet_presence_since_invalid", "Fleet presence must start at its receipt timestamp.")
        if record["predecessor_receipt_id"] is not None:
            _record_ref(record["predecessor_receipt_id"], "fleet-presence-", "predecessor_receipt_id", refuse)
        if record["away_since"] is not None:
            _timestamp_value(record["away_since"], "away_since", refuse)
            if record["mode"] != "PRESENT" or record["predecessor_receipt_id"] is None:
                refuse("fleet_presence_since_invalid", "The prior AWAY timestamp requires a return from AWAY.")
    # Effect rows are post-v1 and may bypass legacy run-record branches below.
    # Validate their shared closed binding at the durable boundary regardless.
    if kind in EFFECT_KINDS:
        _effect_binding(record, refuse)
        if kind == "effect_intent":
            ident = lambda field: _identifier(record[field]) or refuse(f"{field}_invalid", f"{field} must be an identifier")
            ident("requested_by"); _effect_approval_refs(record, refuse); _timestamp_value(record["intended_at_testimony"], "intended_at_testimony", refuse)
        elif kind == "effect_dispatched":
            _record_ref(record["effect_intent_id"], "effect-intent-", "effect_intent_id", refuse); _enum(record["dispatch_adapter"], EFFECT_DISPATCH_ADAPTERS, "dispatch_adapter", refuse); _sha256(record["dispatch_evidence_digest"], "dispatch_evidence_digest", refuse); _timestamp_value(record["dispatched_at_testimony"], "dispatched_at_testimony", refuse)
        elif kind == "effect_acknowledged":
            _record_ref(record["effect_intent_id"], "effect-intent-", "effect_intent_id", refuse); _record_ref(record["effect_dispatched_id"], "effect-dispatched-", "effect_dispatched_id", refuse); _sha256(record["acknowledgement_digest"], "acknowledgement_digest", refuse); _timestamp_value(record["acknowledged_at_testimony"], "acknowledged_at_testimony", refuse)
        elif kind == "effect_confirmed":
            _effect_outcome_refs(record, refuse, acknowledgement=True); _effect_confirmation(record["confirmation"], "confirmation", refuse); _sha256(record["confirmation_evidence_digest"], "confirmation_evidence_digest", refuse); _effect_budget_rows(record["measured_spend"], "measured_spend", refuse); _timestamp_value(record["confirmed_at_testimony"], "confirmed_at_testimony", refuse)
        elif kind in {"effect_failed", "effect_unknown"}:
            _effect_outcome_refs(record, refuse, acknowledgement=False); _enum(record["reason_code"], EFFECT_FAILURE_REASONS if kind == "effect_failed" else EFFECT_UNKNOWN_REASONS, "reason_code", refuse); _sha256(record["failure_evidence_digest" if kind == "effect_failed" else "unknown_evidence_digest"], "evidence_digest", refuse); _enum(record["spend_status"], EFFECT_SPEND_STATUSES, "spend_status", refuse); _effect_nullable_budget_rows(record["measured_spend"], "measured_spend", refuse); _timestamp_value(record["failed_at_testimony" if kind == "effect_failed" else "unknown_at_testimony"], "outcome_at_testimony", refuse)
        elif kind == "effect_reconciled":
            _record_ref(record["effect_intent_id"], "effect-intent-", "effect_intent_id", refuse); _effect_evidence_ref(record["prior_effect_evidence_id"], "prior_effect_evidence_id", refuse); _enum(record["reconciled_outcome"], {"confirmed", "failed", "unknown"}, "reconciled_outcome", refuse); _sha256(record["reconciliation_evidence_digest"], "reconciliation_evidence_digest", refuse); _effect_nullable_confirmation(record["confirmation"], refuse); _enum(record["spend_status"], EFFECT_SPEND_STATUSES, "spend_status", refuse); _effect_nullable_budget_rows(record["measured_spend"], "measured_spend", refuse); _timestamp_value(record["reconciled_at_testimony"], "reconciled_at_testimony", refuse)
        elif kind == "compensation_proposed":
            _record_ref(record["effect_intent_id"], "effect-intent-", "effect_intent_id", refuse); _effect_evidence_ref(record["source_effect_evidence_id"], "source_effect_evidence_id", refuse); _enum(record["reason_code"], EFFECT_COMPENSATION_REASONS, "reason_code", refuse); _sha256(record["compensation_plan_digest"], "compensation_plan_digest", refuse); _sha256(record["compensation_request_digest"], "compensation_request_digest", refuse); _effect_operation_id(record["compensation_operation_id"], "compensation_operation_id", refuse); _enum(record["compensation_risk_class"], {"low", "medium", "high", "critical"}, "compensation_risk_class", refuse); _effect_approval_refs(record, refuse); _timestamp_value(record["proposed_at_testimony"], "proposed_at_testimony", refuse)
        else:
            _record_ref(record["compensation_proposal_id"], "compensation-proposed-", "compensation_proposal_id", refuse); _effect_operation_id(record["compensation_operation_id"], "compensation_operation_id", refuse); _effect_evidence_ref(record["compensation_terminal_evidence_id"], "compensation_terminal_evidence_id", refuse); _timestamp_value(record["executed_at_testimony"], "executed_at_testimony", refuse)


@dataclass
class _RecordChecks:
    record: Dict[str, Any]
    kind: str
    normalized_version: Optional[int]
    integrity: bool
    expected_tenant: str
    refuse: Callable[..., None]

    def ident(self, field: str) -> None:
        if not _identifier(self.record[field]):
            self.refuse(
                f"{field}_invalid",
                f"{field} must be a bounded identifier",
                "pass {0} as a bounded identifier matching [a-z0-9][a-z0-9_-]*".format(field),
            )

    def integer(self, field: str, minimum: int, maximum: int) -> None:
        value = self.record[field]
        if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
            self.refuse(
                f"{field}_invalid",
                f"{field} is outside its v0 integer bounds",
                "pass {0} as an integer within the bounds named in detail".format(field),
            )


def _validate_sequencer_and_credential_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "sequencer_epoch":
        integer("epoch", 1, 2**63 - 1)
        ident("sequencer_id")
        _enum(record["operation"], {"entered", "released", "takeover"}, "operation", refuse)
        _enum(
            record["absence_reason"],
            {"initial", "graceful_release", "host_local_owner_absent"},
            "absence_reason",
            refuse,
        )
        predecessor = record["previous_epoch_record_id"]
        if predecessor is not None:
            _record_ref(
                predecessor,
                "sequencer-epoch-",
                "previous_epoch_record_id",
                refuse,
            )
    elif kind == "credential_lease_granted":
        _attempt_id(record["attempt_id"], "attempt_id", refuse)
        ident("principal")
        _capability(record["capability"], refuse)
        ident("secret_alias")
        integer("ttl_seconds", 1, 2**31 - 1)
        expires_at = _timestamp_value(record["expires_at"], "expires_at", refuse)
        if expires_at <= _timestamp_value(record["timestamp"], "timestamp", refuse):
            refuse("credential_lease_time_invalid", "lease expiry must follow its grant time")
        integer("authority_epoch", 1, 2**63 - 1)
        _record_ref(record["authority_record_id"], "authority-", "authority_record_id", refuse)
        _record_ref(
            record["capability_set_bound_id"],
            "capability-set-bound-", "capability_set_bound_id", refuse,
        )
    elif kind == "credential_lease_consumed":
        _record_ref(record["lease_id"], "credential-lease-", "lease_id", refuse)
        _enum(
            record["delivery_mode"],
            {"inherited_fd", "helper_response"},
            "delivery_mode", refuse,
        )
        _timestamp_value(
            record["consumed_at_testimony"], "consumed_at_testimony", refuse
        )
    elif kind == "credential_lease_revoked":
        _record_ref(record["lease_id"], "credential-lease-", "lease_id", refuse)
        integer("authority_epoch", 1, 2**63 - 1)
        _timestamp_value(
            record["revoked_at_testimony"], "revoked_at_testimony", refuse
        )


def _validate_segment_and_registry_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    integrity = checks.integrity
    if kind == "segment_opened":
        integer("segment_number", 0, 2**63 - 1)
        integer("first_global_ordinal", 1, 2**63 - 1)
        integer("max_records", 1, 100000)
        integer("max_bytes", 65536, 64 * 1024 * 1024)
        predecessor = record["previous_seal_digest"]
        if record["segment_number"] == 0:
            if predecessor is not None:
                refuse("previous_seal_digest_invalid", "segment zero must have a null previous seal digest")
        elif predecessor is None:
            refuse("previous_seal_digest_invalid", "later segments must name the previous seal digest")
        else:
            _sha256(predecessor, "previous_seal_digest", refuse)
    elif kind == "segment_sealed":
        integer("segment_number", 0, 2**63 - 1)
        _record_ref(record["opening_record_id"], "run-segment-opened-", "opening_record_id", refuse)
        integer("last_global_ordinal", 1, 2**63 - 1)
        integer("record_count", 1, 100000)
        integer("byte_length", 1, 64 * 1024 * 1024)
        _sha256(record["segment_sha256"], "segment_sha256", refuse)
        _sha256(record["seal_digest"], "seal_digest", refuse)
        if record["seal_digest"] != segment_seal_digest(record):
            refuse("seal_digest_invalid", "seal_digest must cover the governed segment fields")
    elif kind == "registry_entry":
        ident("node_id")
        validate_role(record["role"], integrity=integrity)
        _enum(record["state"], {"active", "retired"}, "state", refuse)
    elif kind == "node_lease":
        ident("node_id")
        if not isinstance(record["workspace"], str) or not Path(record["workspace"]).is_absolute():
            refuse("node_workspace_invalid", "node lease workspace must be absolute")
        _enum(record["state"], {"active", "retired"}, "state", refuse)
        if record["state"] == "active":
            if "expires_at" not in record or "predecessor_lease_id" in record:
                refuse("node_lease_fields_invalid", "active lease requires expires_at only")
            expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
            observed = _timestamp_value(record["timestamp"], "timestamp", refuse)
            if expires <= observed:
                refuse("node_lease_time_invalid", "active lease expiry must follow its timestamp")
        else:
            if "predecessor_lease_id" not in record or "expires_at" in record:
                refuse("node_lease_fields_invalid", "retired lease requires its predecessor only")
            _record_ref(
                record["predecessor_lease_id"], "lease-", "predecessor_lease_id", refuse
            )
    elif kind == "provider_switch_receipt":
        ident("node_id")
        _record_ref(
            record["previous_registry_entry_id"], "registry-",
            "previous_registry_entry_id", refuse,
        )
        _record_ref(record["registry_entry_id"], "registry-", "registry_entry_id", refuse)
        validate_role(record["previous_harness"], integrity=integrity)
        validate_role(record["harness"], integrity=integrity)
        model_pattern = re.compile(
            r"^[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,126}[A-Za-z0-9])?$"
        )
        for field in ("previous_model", "model"):
            value = record[field]
            if value is None and field == "previous_model":
                continue
            if not isinstance(value, str) or model_pattern.fullmatch(value) is None:
                refuse("model_invalid", f"{field} is not a bounded model identifier")


def _validate_remaining_record_payload(checks: _RecordChecks) -> None:
    """Keep payload checks whose families lack an accepted golden seed."""
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    integrity = checks.integrity
    if kind == "registry_person_record":
        ident("node_id")
        if record["person"] is not None:
            ident("person")
    elif kind in {"fleet_update_started", "fleet_update_step", "fleet_update_completed"}:
        _sha256(record["plan_digest"], "plan_digest", refuse)
        ident("actor")
        _record_ref(record["consent_receipt_id"], "update-consent-", "consent_receipt_id", refuse)
        _enum(record["operation"], {"start", "step", "complete"}, "operation", refuse)
        expected = {"fleet_update_started": "start", "fleet_update_step": "step", "fleet_update_completed": "complete"}[kind]
        if record["operation"] != expected:
            refuse("fleet_update_operation_invalid", "fleet update receipt kind and operation disagree")
        if kind == "fleet_update_started":
            witness = record["recovery_witness"]
            witness_fields = {
                "schema_version", "kind", "inputs", "current_source_sha",
                "target_source_sha", "current_manifest_sha256",
                "target_manifest_sha256", "binding_inventory_sha256",
                "transport_registry_sha256", "target_transport_registry_sha256",
                "waiter_bindings", "target_waiter_digest", "current_encoder_sha256",
                "target_encoder_sha256", "current_transport_pins",
                "target_transport_pins", "current_managed_paths",
                "shared_install_intents", "reader_consequences",
                "seat_binding_consequences", "seat_exclusions",
                "owner_review_batch_digest", "requires_epoch_roll", "stale_pins",
                "moves", "unchanged",
            }
            if not isinstance(witness, dict) or set(witness) != witness_fields:
                refuse("fleet_update_receipt_invalid", "fleet_update_receipt_invalid")
            try:
                witness_digest = hashlib.sha256(json.dumps(
                    witness, ensure_ascii=True, allow_nan=False, sort_keys=True,
                    separators=(",", ":"),
                ).encode("ascii")).hexdigest()
            except (TypeError, ValueError):
                refuse("fleet_update_receipt_invalid", "fleet_update_receipt_invalid")
            if witness_digest != record["plan_digest"]:
                refuse("fleet_update_receipt_invalid", "fleet_update_receipt_invalid")
            try:
                # Import locally: receipt code imports this generic record validator,
                # while start-row validation must also enforce plan derivation.
                from .fleet_update_receipts import authenticate_plan

                authenticate_plan(
                    {**witness, "plan_digest": record["plan_digest"], "apply_argv": []},
                    record["actor"],
                )
            except ProtocolRefusal:
                refuse("fleet_update_receipt_invalid", "fleet_update_receipt_invalid")
        if record["step_kind"] is not None and record["step_kind"] not in {"shared_install", "waiter_binding", "transport_pins", "epoch_roll"}:
            refuse("fleet_update_step_invalid", "fleet update step kind is invalid")
        if kind == "fleet_update_step" and record["step_kind"] is None:
            refuse("fleet_update_step_invalid", "fleet update step requires its kind")
        if kind != "fleet_update_step" and record["step_kind"] is not None:
            refuse("fleet_update_step_invalid", "fleet update terminal rows cannot name a step")
        phase_fields = ("step_ordinal", "step_coordinate", "commit_disposition", "step_evidence")
        if kind != "fleet_update_step":
            if any(record[field] is not None for field in phase_fields):
                refuse("fleet_update_step_invalid", "terminal receipt has step evidence")
        else:
            if type(record["step_ordinal"]) is not int or record["step_ordinal"] < 1 or not isinstance(record["step_coordinate"], dict) or not isinstance(record["step_evidence"], dict) or record["commit_disposition"] not in {"applied", "recovered_post_state", "unchanged"}:
                refuse("fleet_update_step_invalid", "step receipt phase evidence is invalid")
            if (
                record["step_kind"] == "shared_install"
                and record["commit_disposition"] == "unchanged"
            ):
                refuse(
                    "fleet_update_step_invalid",
                    "shared install cannot have an unchanged disposition",
                )
            if record["step_coordinate"].get("kind") != record["step_kind"] or record["step_evidence"].get("kind") != record["step_kind"]:
                refuse("fleet_update_step_invalid", "step receipt evidence discriminator is invalid")
            coordinate = record["step_coordinate"]
            if record["step_kind"] == "shared_install":
                if (
                    set(coordinate) != {"kind", "destination", "metadata_relative"}
                    or not isinstance(coordinate.get("destination"), str)
                    or not coordinate["destination"].startswith("/")
                    or coordinate.get("metadata_relative")
                    != ".floati-install/manifest.v0.json"
                ):
                    refuse("fleet_update_step_invalid", "shared install coordinate is invalid")
            elif record["step_kind"] == "waiter_binding":
                if (
                    set(coordinate) != {"kind", "index", "configuration", "store", "trust_key"}
                    or type(coordinate.get("index")) is not int
                    or coordinate["index"] < 0
                    or not isinstance(coordinate.get("configuration"), str)
                    or not coordinate["configuration"].startswith("/")
                    or not isinstance(coordinate.get("store"), str)
                    or not coordinate["store"].startswith("/")
                    or coordinate.get("trust_key") is not None and not isinstance(coordinate.get("trust_key"), str)
                ):
                    refuse("fleet_update_step_invalid", "waiter binding coordinate is invalid")
            elif record["step_kind"] == "transport_pins":
                if (
                    set(coordinate) != {"kind", "registry", "transport"}
                    or not isinstance(coordinate.get("registry"), str)
                    or not coordinate["registry"].startswith("/")
                    or not _identifier(coordinate.get("transport"))
                ):
                    refuse("fleet_update_step_invalid", "transport pin coordinate is invalid")
            elif set(coordinate) != {"kind"}:
                refuse("fleet_update_step_invalid", "non-G2 step coordinate is invalid")
            if record["step_kind"] == "shared_install":
                evidence = record["step_evidence"]
                required_evidence = {
                    "kind", "journal_path", "join_id", "predecessor_ordinal",
                    "predecessor_entry_hash", "first_ordinal", "last_ordinal",
                    "entry_hashes",
                }
                if set(evidence) != required_evidence:
                    refuse("fleet_update_step_invalid", "shared install journal evidence has an invalid shape")
                if (
                    not isinstance(evidence["journal_path"], str)
                    or not evidence["journal_path"].startswith("/")
                    or not isinstance(evidence["join_id"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", evidence["join_id"]) is None
                    or type(evidence["first_ordinal"]) is not int
                    or evidence["first_ordinal"] < 1
                    or type(evidence["last_ordinal"]) is not int
                    or evidence["last_ordinal"] < evidence["first_ordinal"]
                    or not isinstance(evidence["entry_hashes"], list)
                    or len(evidence["entry_hashes"]) != evidence["last_ordinal"] - evidence["first_ordinal"] + 1
                    or any(not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None for value in evidence["entry_hashes"])
                ):
                    refuse("fleet_update_step_invalid", "shared install journal evidence is invalid")
                previous_ordinal = evidence["predecessor_ordinal"]
                previous_hash = evidence["predecessor_entry_hash"]
                if previous_ordinal is None:
                    if previous_hash is not None or evidence["first_ordinal"] != 1:
                        refuse("fleet_update_step_invalid", "shared install journal predecessor is invalid")
                elif (
                    type(previous_ordinal) is not int
                    or previous_ordinal < 1
                    or previous_ordinal + 1 != evidence["first_ordinal"]
                    or not isinstance(previous_hash, str)
                    or re.fullmatch(r"[0-9a-f]{64}", previous_hash) is None
                ):
                    refuse("fleet_update_step_invalid", "shared install journal predecessor is invalid")
            if record["step_kind"] == "waiter_binding":
                evidence = record["step_evidence"]
                if set(evidence) != {"kind", "hook_post_observation"} or not isinstance(evidence.get("hook_post_observation"), dict):
                    refuse("fleet_update_step_invalid", "waiter post-trust evidence has an invalid shape")
                observation = evidence["hook_post_observation"]
                if set(observation) != {"hook_trust_key", "current_hook_hash", "observed_trusted_hash", "observed_enabled"}:
                    refuse("fleet_update_step_invalid", "waiter post-trust observation has an invalid shape")
                if (
                    not isinstance(observation["hook_trust_key"], str)
                    or not isinstance(observation["current_hook_hash"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", observation["current_hook_hash"]) is None
                    or observation["observed_trusted_hash"] is not None and (not isinstance(observation["observed_trusted_hash"], str) or re.fullmatch(r"[0-9a-f]{64}", observation["observed_trusted_hash"]) is None)
                    or observation["observed_enabled"] is not None and type(observation["observed_enabled"]) is not bool
                ):
                    refuse("fleet_update_step_invalid", "waiter post-trust observation is invalid")
            if record["step_kind"] == "transport_pins":
                evidence = record["step_evidence"]
                if set(evidence) != {
                    "kind", "registry", "transport", "registry_before_sha256",
                    "registry_after_sha256", "previous_source_sha",
                    "target_source_sha", "epoch_roll_state",
                }:
                    refuse("fleet_update_step_invalid", "transport pin evidence has an invalid shape")
                if (
                    not isinstance(evidence["registry"], str)
                    or evidence["registry"] != coordinate["registry"]
                    or not isinstance(evidence["transport"], str)
                    or evidence["transport"] != coordinate["transport"]
                    or not isinstance(evidence["registry_before_sha256"], str)
                    or not isinstance(evidence["registry_after_sha256"], str)
                    or not isinstance(evidence["previous_source_sha"], str)
                    or not isinstance(evidence["target_source_sha"], str)
                    or not isinstance(evidence["epoch_roll_state"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", evidence["registry_before_sha256"]) is None
                    or re.fullmatch(r"[0-9a-f]{64}", evidence["registry_after_sha256"]) is None
                    or re.fullmatch(r"[0-9a-f]{40}", evidence["previous_source_sha"]) is None
                    or re.fullmatch(r"[0-9a-f]{40}", evidence["target_source_sha"]) is None
                    or evidence["epoch_roll_state"] not in {"not_required", "completed"}
                ):
                    refuse("fleet_update_step_invalid", "transport pin evidence is invalid")
        for field in ("pre_digest", "post_digest"):
            value = record[field]
            if (kind == "fleet_update_step" and (not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None)) or (kind != "fleet_update_step" and value is not None):
                refuse("fleet_update_digest_invalid", "fleet update pre/post digest fields are invalid")
        _enum(record["state"], {"started", "completed"}, "state", refuse)
        if (kind == "fleet_update_started") != (record["state"] == "started"):
            refuse("fleet_update_state_invalid", "fleet update receipt state is invalid")
        predecessor = record["predecessor_receipt_id"]
        if predecessor is not None:
            if not isinstance(predecessor, str) or re.fullmatch(r"fleet-update-(?:started|step|completed)-" + _UUID7, predecessor) is None:
                refuse("predecessor_receipt_id_invalid", "fleet update predecessor receipt id is invalid")
        if not isinstance(record["idempotency_key"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", record["idempotency_key"]):
            refuse("idempotency_key_invalid", "fleet update idempotency key is invalid")
        _sha256(record["owner_review_batch_digest"], "owner_review_batch_digest", refuse)
        if not isinstance(record["reader_consequences"], list) or not isinstance(record["seat_binding_consequences"], list) or not isinstance(record["seat_exclusions"], list):
            refuse("fleet_update_owner_review_invalid", "fleet update owner review arrays are invalid")
        readers = record["reader_consequences"]
        consequences = record["seat_binding_consequences"]
        exclusions = record["seat_exclusions"]
        try:
            batch_payload = json.dumps({"reader_consequences": readers, "seat_binding_consequences": consequences, "seat_exclusions": exclusions}, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("ascii")
        except (TypeError, ValueError):
            refuse(
                "fleet_update_owner_review_invalid",
                "fleet update owner review evidence is not canonical JSON",
            )
        if record["owner_review_batch_digest"] != hashlib.sha256(batch_payload).hexdigest():
            refuse("fleet_update_owner_review_invalid", "fleet update owner review digest is not canonical")
        reader_fields = {"reader", "surface", "registry", "transport", "manifest_path", "current_schema_version", "target_schema_version", "added_fields", "removed_fields", "change", "compatibility_after_update", "remedy"}
        if len(readers) > 1:
            refuse("fleet_update_owner_review_invalid", "fleet update repeats a reader consequence")
        for row in readers:
            if not isinstance(row, dict) or set(row) != reader_fields:
                refuse("fleet_update_owner_review_invalid", "fleet update reader consequence has an invalid shape")
            if (
                row["reader"] != "codex_fleet_bus_gateway"
                or row["surface"] != "install_manifest"
                or type(row["current_schema_version"]) is not int
                or type(row["target_schema_version"]) is not int
                or row["current_schema_version"] != 0
                or row["target_schema_version"] != 1
                or row["added_fields"] != ["ownership"]
                or row["removed_fields"] != []
                or row["change"] != "additive_widened"
                or row["compatibility_after_update"] != "not_observed"
                or row["remedy"] != "review the Codex fleet gateway reader before applying the widened manifest vocabulary"
            ):
                refuse("fleet_update_owner_review_invalid", "fleet update reader consequence formula is invalid")
            for field in ("registry", "manifest_path"):
                value = row[field]
                if not isinstance(value, str) or not Path(value).is_absolute() or str(Path(value)) != value:
                    refuse("fleet_update_owner_review_invalid", "fleet update reader consequence coordinate is invalid")
            if not _identifier(row["transport"]):
                refuse("fleet_update_owner_review_invalid", "fleet update reader consequence coordinate is invalid")
        consequence_fields = {"node_id", "workspace", "harness", "configuration", "store", "association_basis", "hook_trust_key", "current_hook_hash", "target_hook_hash", "observed_trusted_hash", "observed_enabled", "current_waiter_digest", "target_waiter_digest", "trust_rotated_by_update", "review_required_after_update", "enable_required_after_update", "relaunch_required_after_update", "reachability_after_update", "remedy"}
        exclusion_fields = {"node_id", "workspace", "authoritative_state", "harness", "reason"}
        consequence_keys = []
        for row in consequences:
            if not isinstance(row, dict) or set(row) != consequence_fields:
                refuse("fleet_update_owner_review_invalid", "fleet update consequence has an invalid shape")
            if not _identifier(row["node_id"]) or not all(isinstance(row[field], str) and row[field].startswith("/") for field in ("workspace", "configuration", "store")):
                refuse("fleet_update_owner_review_invalid", "fleet update consequence coordinate is invalid")
            validate_role(row["harness"], integrity=integrity)
            if row["association_basis"] != "conservative_root_scope" or not isinstance(row["hook_trust_key"], str) or not row["hook_trust_key"]:
                refuse("fleet_update_owner_review_invalid", "fleet update consequence association is invalid")
            for field in ("current_hook_hash", "target_hook_hash", "current_waiter_digest", "target_waiter_digest"):
                _sha256(row[field], field, refuse)
            if row["observed_trusted_hash"] is not None:
                _sha256(row["observed_trusted_hash"], "observed_trusted_hash", refuse)
            for field in ("observed_enabled", "trust_rotated_by_update", "review_required_after_update", "enable_required_after_update", "relaunch_required_after_update"):
                if not isinstance(row[field], bool):
                    refuse("fleet_update_owner_review_invalid", "fleet update consequence boolean is invalid")
            rotated = row["current_hook_hash"] != row["target_hook_hash"]
            review = row["target_hook_hash"] != row["observed_trusted_hash"]
            enable = row["observed_enabled"] is not True
            relaunch = rotated or review or enable
            remedies = []
            if enable:
                remedies.append("enable the exact Stop hook in Codex settings")
            if review:
                remedies.append("review and trust the exact Stop hook in Codex settings")
            if relaunch:
                remedies.append("relaunch the affected session")
            if (row["trust_rotated_by_update"], row["review_required_after_update"], row["enable_required_after_update"], row["relaunch_required_after_update"]) != (rotated, review, enable, relaunch):
                refuse("fleet_update_owner_review_invalid", "fleet update consequence flags are not derived from hook observation")
            if row["reachability_after_update"] != ("unknown_until_review_and_relaunch" if relaunch else "not_observed") or row["remedy"] != (";".join(remedies) if remedies else None):
                refuse("fleet_update_owner_review_invalid", "fleet update consequence disposition is invalid")
            consequence_keys.append((row["node_id"], row["workspace"], row["configuration"]))
        if consequence_keys != sorted(consequence_keys) or len(set(consequence_keys)) != len(consequence_keys):
            refuse("fleet_update_owner_review_invalid", "fleet update consequences are not sorted and unique")
        exclusion_keys = []
        for row in exclusions:
            if not isinstance(row, dict) or set(row) != exclusion_fields:
                refuse("fleet_update_owner_review_invalid", "fleet update exclusion has an invalid shape")
            if not _identifier(row["node_id"]) or not isinstance(row["workspace"], str) or not row["workspace"].startswith("/"):
                refuse("fleet_update_owner_review_invalid", "fleet update exclusion coordinate is invalid")
            validate_role(row["harness"], integrity=integrity)
            allowed_exclusions = {("retired", "node_retired"), ("lease_expired", "lease_expired"), ("active", "harness_not_codex")}
            if (row["authoritative_state"], row["reason"]) not in allowed_exclusions:
                refuse("fleet_update_owner_review_invalid", "fleet update exclusion disposition is invalid")
            exclusion_keys.append((row["node_id"], row["workspace"], row["reason"]))
        if exclusion_keys != sorted(exclusion_keys) or len(set(exclusion_keys)) != len(exclusion_keys):
            refuse("fleet_update_owner_review_invalid", "fleet update exclusions are not sorted and unique")
        if kind == "fleet_update_completed":
            if (
                not isinstance(record["previous_source_sha"], str)
                or re.fullmatch(r"[0-9a-f]{40}", record["previous_source_sha"]) is None
                or not isinstance(record["target_source_sha"], str)
                or re.fullmatch(r"[0-9a-f]{40}", record["target_source_sha"]) is None
                or not isinstance(record["epoch_roll_state"], str)
                or record["epoch_roll_state"] not in {"not_required", "completed"}
                or any(not isinstance(record[field], str) or re.fullmatch(r"[0-9a-f]{64}", record[field]) is None for field in ("registry_before_sha256", "registry_after_sha256"))
            ):
                refuse("fleet_update_completion_invalid", "fleet update terminal projection is invalid")
            if not isinstance(record["step_receipt_ids"], list) or not isinstance(record["moves"], list) or not isinstance(record["unchanged"], list):
                refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
            steps = record["step_receipt_ids"]
            if len(steps) != len(set(steps)):
                refuse("fleet_update_completion_invalid", "fleet update completion repeats a step receipt")
            for value in steps:
                _record_ref(value, "fleet-update-step-", "step_receipt_ids", refuse)
            def absolute(value: object) -> bool:
                return (
                    isinstance(value, str)
                    and Path(value).is_absolute()
                    and str(Path(value)) == value
                )

            def pins(value: object) -> bool:
                return (
                    isinstance(value, dict)
                    and set(value) == {"manifest_sha256", "source_sha"}
                    and isinstance(value["manifest_sha256"], str)
                    and re.fullmatch(r"[0-9a-f]{64}", value["manifest_sha256"]) is not None
                    and isinstance(value["source_sha"], str)
                    and re.fullmatch(r"[0-9a-f]{40}", value["source_sha"]) is not None
                )

            def action_row(row: object, *, allow_generation: bool) -> tuple[str, str]:
                if not isinstance(row, dict) or not isinstance(row.get("kind"), str):
                    refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                kind = row["kind"]
                path = row.get("path")
                if not absolute(path):
                    refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                if kind == "shared_install":
                    if set(row) != {"kind", "path", "from", "to"}:
                        refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                    _sha256(row["from"], "moves.from", refuse)
                    _sha256(row["to"], "moves.to", refuse)
                elif kind == "transport_pins":
                    if set(row) != {"kind", "path", "from", "to"} or not pins(row["from"]) or not pins(row["to"]):
                        refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                elif kind == "waiter_binding":
                    if set(row) != {
                        "kind", "path", "store", "configuration_from_sha256",
                        "configuration_to_sha256", "current_tree_digest",
                        "target_tree_digest",
                    } or not absolute(row.get("store")):
                        refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                    for field in (
                        "configuration_from_sha256", "configuration_to_sha256",
                        "current_tree_digest", "target_tree_digest",
                    ):
                        _sha256(row[field], "moves." + field, refuse)
                elif kind == "waiter_generation" and allow_generation:
                    if set(row) != {
                        "kind", "path", "named_tree_digest", "current_tree_digest",
                        "retained",
                    } or row["retained"] is not True:
                        refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                    _sha256(row["named_tree_digest"], "unchanged.named_tree_digest", refuse)
                    _sha256(row["current_tree_digest"], "unchanged.current_tree_digest", refuse)
                else:
                    refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
                return kind, str(path)

            move_keys = [action_row(row, allow_generation=False) for row in record["moves"]]
            unchanged_keys = [action_row(row, allow_generation=True) for row in record["unchanged"]]
            if (
                move_keys != sorted(move_keys)
                or unchanged_keys != sorted(unchanged_keys)
                or len(move_keys) != len(set(move_keys))
                or len(unchanged_keys) != len(set(unchanged_keys))
                or set(move_keys) & set(unchanged_keys)
            ):
                refuse("fleet_update_completion_invalid", "fleet update completion fields are invalid")
    elif kind == "lane_spawn_receipt":
        ident("profile")
        ident("node_id")
        ident("actor")
        integer("ordinal", 1, 1000000)
        _enum(record["state"], {"complete", "spawn_incomplete"}, "state", refuse)
        if record["failing_step"] is not None:
            _enum(
                record["failing_step"],
                {"workspace", "registry"},
                "failing_step",
                refuse,
            )
        if record["state"] == "complete" and record["failing_step"] is not None:
            refuse("lane_spawn_receipt_invalid", "complete spawn cannot name a failing step")
        artifacts = record["artifacts"]
        if not isinstance(artifacts, dict) or set(artifacts) != {
            "workspace", "registry_entry_id", "role_record_id", "lease_id",
            "committer_name", "committer_email",
        }:
            refuse("lane_spawn_artifacts_invalid", "spawn artifacts are malformed")
        for field, value in artifacts.items():
            if field == "lease_id" and value is None:
                continue
            _bounded_string(value, 1, 4096, "spawn artifact", refuse)
        compensated = record["compensated"]
        if (
            not isinstance(compensated, list)
            or len(compensated) > 8
            or any(value not in {"workspace"} for value in compensated)
        ):
            refuse("lane_spawn_compensation_invalid", "spawn compensation is malformed")
    elif kind == "journal_checkpoint_state":
        ident("journal_id")
        integer("through_seq", 1, 2**63 - 1)
        integer("byte_length", 1, 64 * 1024 * 1024)
        _sha256(record["head_sha256"], "head_sha256", refuse)
        _sha256(record["checkpoint_sha256"], "checkpoint_sha256", refuse)
    elif kind == "seat_migration_receipt":
        if normalized_version != 1:
            refuse("schema_version_invalid", "migration receipts require version one")
        _identifier(record["node_id"]) or refuse("node_id_invalid", "node_id must be an identifier")
        _identifier(record["coordinator"]) or refuse("node_id_invalid", "coordinator must be an identifier")
        for field in ("workspace", "idempotency_key"):
            _bounded_string(record[field], 1, 1024 if field == "workspace" else 128, field, refuse)
        if _terminal_unsafe(record["workspace"]) or _terminal_unsafe(record["idempotency_key"]):
            refuse("seat_migration_record_invalid", "migration identity is terminal-unsafe")
        if not isinstance(record["coordinate_digest"], str) or re.fullmatch(r"[0-9a-f]{64}", record["coordinate_digest"]) is None:
            refuse("seat_migration_record_invalid", "migration coordinate digest is invalid")
        for field in ("declaration_created", "governance_created"):
            if not isinstance(record[field], bool):
                refuse("seat_migration_record_invalid", field + " must be a boolean")
    elif kind == "mcp_integration_pin":
        if (
            not isinstance(record["integration_id"], str)
            or not 1 <= len(record["integration_id"]) <= 256
            or re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9._-]*", record["integration_id"]
            ) is None
        ):
            refuse(
                "integration_id_invalid",
                "integration_id must be a bounded MCP integration identifier",
            )

        command = record["server_command"]
        if (
            not isinstance(command, list)
            or not 1 <= len(command) <= 128
            or any(
                not isinstance(argument, str)
                or not 1 <= len(argument) <= 4096
                or _terminal_unsafe(argument)
                for argument in command
            )
            or not Path(command[0]).is_absolute()
        ):
            refuse(
                "server_command_invalid",
                "server_command must be bounded ordered argv with an absolute executable",
            )

        nullable_fields = frozenset({
            "server_executable_digest", "server_config_digest",
        })
        for field in nullable_fields:
            if record[field] is not None:
                _sha256(record[field], field, refuse)
        _enum(record["transport"], {"stdio", "local_socket"}, "transport", refuse)
        _capability_set(
            record["declared_capabilities"], "declared_capabilities", refuse
        )

        tools = record["tools"]
        if not isinstance(tools, list) or len(tools) > 256:
            refuse("tools_invalid", "tools must be a bounded sorted unique table")
        names = []
        for tool in tools:
            if not isinstance(tool, dict) or set(tool) != {
                "name", "schema_digest", "description_digest"
            }:
                refuse("tools_invalid", "tool pins require the exact closed fields")
            name = tool["name"]
            if (
                not isinstance(name, str)
                or not 1 <= len(name) <= 256
                or _terminal_unsafe(name)
            ):
                refuse("tools_invalid", "tool names must be bounded safe strings")
            for field in ("schema_digest", "description_digest"):
                if (
                    not isinstance(tool[field], str)
                    or re.fullmatch(r"[0-9a-f]{64}", tool[field]) is None
                ):
                    refuse("tools_invalid", "tool pin digests must be lowercase SHA-256")
            names.append(name)
        if names != sorted(set(names)):
            refuse("tools_invalid", "tool pins must be sorted and unique by name")

        _enum(
            record["network_posture"],
            {"none", "pinned_server_only"},
            "network_posture",
            refuse,
        )
        _timestamp_value(record["first_seen"], "first_seen", refuse)
        _timestamp_value(record["last_verified"], "last_verified", refuse)
        _enum(record["pin_state"], {"pinned"}, "pin_state", refuse)

        unknown = record["unknown_fields"]
        if (
            not isinstance(unknown, list)
            or any(
                not isinstance(field, str) or field not in nullable_fields
                for field in unknown
            )
            or unknown != sorted(set(unknown))
        ):
            refuse(
                "unknown_fields_invalid",
                "unknown_fields must be a sorted unique subset of nullable pin fields",
            )
        for field in nullable_fields:
            if record[field] is None and field not in unknown:
                refuse(
                    "mcp_pin_unknown_unnamed",
                    f"null {field} must be named in unknown_fields",
                )
            if field in unknown and record[field] is not None:
                refuse(
                    "mcp_pin_unknown_contradicted",
                    f"unknown field {field} must be null",
                )
    elif kind == "hook_burn_record":
        # A burn record is testimony about ONE observed hook invocation. Every
        # refusal here names the way a record could claim behaviour it never
        # witnessed, or could carry the host it ran on into a durable artifact.
        if (
            not isinstance(record["release_id"], str)
            or _HOOK_BURN_RELEASE.fullmatch(record["release_id"]) is None
        ):
            refuse(
                "hook_burn_release_invalid",
                "release_id must spell the package version the burn ran against",
                remedy="record the version floati/__init__.py assigns in the tree that ran the burn",
            )
        _sha256(record["hook_command_sha256"], "hook_command_sha256", refuse)
        group_index = _json_integer(record["hook_group_index"])
        if group_index is None or not 0 <= group_index <= 1023:
            refuse(
                "hook_burn_hook_identity_invalid",
                "hook_group_index must name the Stop array position that ran",
                remedy="record the integer index of the executed Stop group",
            )
        shape = record["hooks_path_shape"]
        if (
            not isinstance(shape, str)
            or _HOOK_BURN_PATH_SHAPE.fullmatch(shape) is None
        ):
            refuse(
                "hook_burn_path_shape_hostful",
                "hooks_path_shape must keep the path shape and lose the host prefix",
                remedy="replace the host root with a <placeholder> segment before recording the path",
            )
        _enum(
            record["invocation_source"],
            HOOK_BURN_INVOCATION_SOURCES,
            "invocation_source",
            refuse,
        )
        exit_code = _json_integer(record["observed_exit_code"])
        if exit_code is None or not 0 <= exit_code <= 255:
            refuse(
                "hook_burn_exit_code_invalid",
                "observed_exit_code must be the status the invocation actually returned",
                remedy="record the integer exit status the hook invocation returned",
            )
        effects = record["observed_effects"]
        if (
            not isinstance(effects, list)
            or not 1 <= len(effects) <= 16
            or any(effect not in HOOK_BURN_EFFECT_CLASSES for effect in effects)
            or effects != sorted(set(effects))
        ):
            refuse(
                "hook_burn_effects_invalid",
                "observed_effects must be a sorted unique subset of the closed effect vocabulary",
                remedy="derive the effect classes from the observed run rather than naming new ones",
            )
        unknown = record["unknown_fields"]
        if (
            not isinstance(unknown, list)
            or any(
                not isinstance(field, str) or field not in HOOK_BURN_NULLABLE_FIELDS
                for field in unknown
            )
            or unknown != sorted(set(unknown))
        ):
            refuse(
                "hook_burn_unknown_invalid",
                "unknown_fields must be a sorted unique subset of nullable burn fields",
                remedy="name only the nullable burn fields that were not measured",
            )
        for field in sorted(HOOK_BURN_NULLABLE_FIELDS):
            if record[field] is None and field not in unknown:
                refuse(
                    "hook_burn_unknown_unnamed",
                    f"null {field} must be named in unknown_fields",
                    remedy=f"add {field} to unknown_fields or record its measured value",
                )
            if field in unknown and record[field] is not None:
                refuse(
                    "hook_burn_unknown_contradicted",
                    f"unknown field {field} must be null",
                    remedy=f"remove {field} from unknown_fields or clear its value",
                )
        if record["capture_sha256"] is None:
            refuse(
                "hook_burn_unwitnessed",
                "a burn record without a capture digest is a declaration, not an observation",
                remedy="capture the invocation's status, streams and touched paths and record their digest",
            )
        _sha256(record["capture_sha256"], "capture_sha256", refuse)


def _validate_role_and_route_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind == "role_template_write_receipt":
        ident("role")
        _enum(record["operation"], {"new", "import", "edit"}, "operation", refuse)
        _enum(record["state"], {"prepared", "applied"}, "state", refuse)
        if record["path"] != "roles/custom/" + record["role"] + ".json":
            refuse("role_template_path_invalid", "role template path must match its custom role")
        for field in ("request_sha256", "after_sha256", "template_sha256"):
            _sha256(record[field], field, refuse)
        if record["operation"] == "edit":
            _sha256(record["before_sha256"], "before_sha256", refuse)
        elif record["before_sha256"] is not None:
            refuse("role_template_before_invalid", "new and imported roles must not name prior file evidence")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
        predecessor = record["predecessor_receipt_id"]
        if record["state"] == "prepared":
            if predecessor is not None:
                refuse("role_template_predecessor_invalid", "prepared role template write has no predecessor")
        else:
            _record_ref(predecessor, "role-template-write-", "predecessor_receipt_id", refuse)
    elif kind == "declared_route_receipt":
        ident("from_node")
        ident("to_node")
        if record["from_node"] == record["to_node"]:
            refuse("route_endpoints_invalid", "a route needs two distinct nodes")
        _enum(record["action"], {"add", "remove"}, "action", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "registry_role_record" and normalized_version == 1:
        ident("node_id")
        _enum(record["state"], {"retired"}, "state", refuse)
        _record_ref(record["predecessor_role_record_id"], "registry-role-",
                    "predecessor_role_record_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "registry_role_record":
        ident("node_id")
        ident("template_role")
        integer("template_version", 1, 1000000)
        _sha256(record["template_sha256"], "template_sha256", refuse)
        if not isinstance(record["answers"], dict) or not 1 <= len(record["answers"]) <= 32:
            refuse("role_answers_invalid", "role answers must be a non-empty bounded object")
        for key, value in record["answers"].items():
            if not _identifier(key) or not isinstance(value, str) or not 1 <= len(value) <= 500:
                refuse("role_answers_invalid", "role answers are malformed")
        _enum(record["state"], {"active"}, "state", refuse)
        predecessor = record["predecessor_role_record_id"]
        if predecessor is not None:
            _record_ref(
                predecessor, "registry-role-", "predecessor_role_record_id", refuse
            )
    elif kind == "registry_role_transfer":
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        ident("from_node")
        ident("to_node")
        ident("from_role_before")
        ident("from_role_after")
        ident("to_role_after")
        if record["to_role_before"] is not None:
            ident("to_role_before")
        _record_ref(
            record["target_role_record_id"], "registry-role-", "target_role_record_id", refuse
        )
        _record_ref(
            record["vacated_role_record_id"], "registry-role-", "vacated_role_record_id", refuse
        )
        _enum(record["state"], {"complete"}, "state", refuse)


def _validate_lane_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    integrity = checks.integrity
    if kind == "lane_workspace_record":
        _validate_lane_workspace_record(record, integrity=integrity)
    elif kind == "lane_teardown_receipt":
        ident("profile")
        ident("node_id")
        ident("actor")
        integer("ordinal", 1, 1000000)
        _enum(record["state"], {"complete"}, "state", refuse)
        for field in ("removed", "retained"):
            values = record[field]
            if (
                not isinstance(values, list)
                or not (0 if field == "removed" else 1) <= len(values) <= 32
                or any(not isinstance(value, str) or not 1 <= len(value) <= 4096 for value in values)
            ):
                refuse("lane_teardown_receipt_invalid", f"{field} testimony is malformed")


def _validate_quota_and_tide_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind == "quota_receipt_record":
        ident("provider")
        _bounded_string(record["endpoint_id"], 1, 256, "endpoint_id", refuse)
        facts = record["facts"]
        if not isinstance(facts, list) or not 1 <= len(facts) <= 16:
            refuse("quota_facts_invalid", "quota facts must be a bounded nonempty list")
        fact_keys = []
        fact_identities = []
        for fact in facts:
            if not isinstance(fact, dict) or set(fact) != {
                "provider", "surface", "state", "stamp", "source",
                "evidence_digest", "observed_at", "resets_at",
            }:
                refuse("quota_fact_invalid", "quota fact fields are malformed")
            if fact["provider"] != record["provider"]:
                refuse("quota_fact_invalid", "quota fact provider does not match its receipt")
            _bounded_string(fact["surface"], 1, 256, "quota surface", refuse)
            state = fact["state"]
            if not isinstance(state, dict) or set(state) != {"kind", "value"}:
                refuse("quota_state_invalid", "quota state is malformed")
            _enum(state["kind"], {"consumed_fraction", "session_tokens", "unknown"}, "quota state kind", refuse)
            value = state["value"]
            if state["kind"] == "unknown":
                if value is not None:
                    refuse("quota_state_invalid", "unknown quota state cannot carry a value")
            elif state["kind"] == "consumed_fraction":
                if not isinstance(value, str) or re.fullmatch(r"(?:0\.[0-9]{6}|1\.000000)", value) is None:
                    refuse("quota_state_invalid", "quota fraction is not canonical")
            elif not isinstance(value, str) or re.fullmatch(r"(?:0|[1-9][0-9]*)", value) is None:
                refuse("quota_state_invalid", "quota token count is not canonical")
            _enum(fact["stamp"], {"MEASURED", "DERIVED", "ESTIMATE"}, "quota stamp", refuse)
            _bounded_string(fact["source"], 1, 4096, "quota source", refuse)
            _sha256(fact["evidence_digest"], "evidence_digest", refuse)
            observed = _timestamp_value(fact["observed_at"], "observed_at", refuse)
            reset = fact["resets_at"]
            if reset is not None and _timestamp_value(reset, "resets_at", refuse) < observed:
                refuse("resets_at_invalid", "quota reset precedes its observation")
            fact_keys.append((fact["surface"], fact["observed_at"], fact["evidence_digest"]))
            fact_identities.append((fact["surface"], fact["observed_at"]))
        if fact_keys != sorted(fact_keys) or len(set(fact_identities)) != len(fact_identities):
            refuse("quota_facts_invalid", "quota facts must be ordered and unique")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        _sha256(record["receipt_digest"], "receipt_digest", refuse)
    elif kind == "tide_policy_record":
        ident("node_id")
        _bounded_string(record["harness"], 1, 64, "harness", refuse)
        ident("metric")
        if not isinstance(record["threshold"], str) or re.fullmatch(r"(?:0\.[0-9]{6}|[1-9][0-9]*)", record["threshold"]) is None:
            refuse("tide_threshold_invalid", "tide threshold is not canonical numeric text")
        _enum(record["action"], {"recommend", "direct"}, "action", refuse)
        _enum(record["access_class"], {"A", "B"}, "access_class", refuse)
        _enum(
            record["stamp"],
            {"DERIVED", "SELF_REPORTED", "MEASURED_OR_DERIVED"}
            if normalized_version == 1
            else {"DERIVED", "SELF_REPORTED"},
            "stamp",
            refuse,
        )
        _bounded_string(record["formula"], 1, 500, "formula", refuse)
        _repository_document(record["receipt_path"], refuse)
        _enum(record["state"], {"active", "cleared"}, "state", refuse)
        predecessor = record["predecessor_policy_id"]
        if predecessor is not None:
            _record_ref(predecessor, "tide-policy-", "predecessor_policy_id", refuse)
        if record["state"] == "cleared" and predecessor is None:
            refuse("tide_policy_predecessor_invalid", "cleared tide policy needs its predecessor")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    elif kind == "tide_receipt":
        ident("node_id")
        _bounded_string(record["harness"], 1, 64, "harness", refuse)
        _record_ref(record["policy_id"], "tide-policy-", "policy_id", refuse)
        ident("metric")
        for field in ("value", "threshold"):
            if not isinstance(record[field], str) or re.fullmatch(r"(?:0|0\.[0-9]+|[1-9][0-9]*(?:\.[0-9]+)?)", record[field]) is None:
                refuse(f"tide_{field}_invalid", f"tide {field} is not canonical numeric text")
        _enum(
            record["stamp"],
            {"MEASURED", "DERIVED", "SELF_REPORTED"}
            if normalized_version == 1
            else {"DERIVED", "SELF_REPORTED"},
            "stamp",
            refuse,
        )
        _enum(record["access_class"], {"A", "B"}, "access_class", refuse)
        _bounded_string(record["formula"], 1, 500, "formula", refuse)
        sources = record["sources"]
        if not isinstance(sources, list) or not 1 <= len(sources) <= 16:
            refuse("tide_sources_invalid", "tide sources must be a bounded nonempty list")
        for source in sources:
            _bounded_string(source, 1, 4096, "source", refuse)
        _enum(record["evaluation_state"], {"crossed", "recommended", "directed", "rearmed", "state_flushed"}, "evaluation_state", refuse)
        _enum(record["action"], {"recommend", "direct"}, "action", refuse)
        integer("crossing_epoch", 1, 2**63 - 1)
        for field, prefix in (
            ("crossing_receipt_id", "tide-receipt-"),
            ("state_flush_receipt_id", "node-state-flush-"),
            ("envelope_id", "msg-"),
        ):
            value = record[field]
            if value is not None:
                _record_ref(value, prefix, field, refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    elif kind == "tide_testimony_record":
        ident("node_id")
        _bounded_string(record["harness"], 1, 64, "harness", refuse)
        ident("metric")
        if not isinstance(record["value"], str) or re.fullmatch(r"0\.[0-9]{6}", record["value"]) is None:
            refuse("tide_value_invalid", "testimony value must be a canonical fraction")
        _enum(record["command"], {"/context", "/status", "/usage", "/cost"}, "command", refuse)
        _enum(record["access_class"], {"B"}, "access_class", refuse)
        _enum(record["stamp"], {"SELF_REPORTED"}, "stamp", refuse)
        _bounded_string(record["formula"], 1, 500, "formula", refuse)
        _repository_document(record["receipt_path"], refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)


def _validate_message_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    integrity = checks.integrity
    expected_tenant = checks.expected_tenant
    if kind == "native_dispatch_launcher_record":
        from .native_dispatch_launcher import validate_native_launcher_sender

        ident("sender_node_id")
        for field, prefix in (("message_id", "msg-"), ("session_claim_id", "codex-wait-session-")):
            if not isinstance(record[field], str) or re.fullmatch(prefix + _UUID7, record[field]) is None:
                refuse("native_dispatch_launcher_invalid", "launcher testimony requires exact message and claim IDs")
        validate_native_launcher_sender(record, refuse)
    elif kind == "message_envelope":
        ident("sender"); ident("recipient")
        if "message_class" in record:
            _enum(record["message_class"], {"normal", "fyi"}, "message_class", refuse)
        _repository(record["repo"], refuse)
        _git_sha(record["sha"], refuse)
        _repository_document(record["doc"], refuse)
        _bounded_note(record["note"], refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if "reply_to" in record and (
            not isinstance(record["reply_to"], str)
            or re.fullmatch("msg-" + _UUID7, record["reply_to"]) is None
        ):
            refuse("reply_to_invalid", "reply_to must use the message UUIDv7 prefix")
        if "worker_session_id" in record:
            _opaque_identifier(record["worker_session_id"], "worker_session_id", refuse)
        if "attempt_binding" in record:
            _attempt_binding(
                record["attempt_binding"], record.get("worker_session_id"), refuse
            )
    elif kind == "delivery_claim":
        if not isinstance(record["sha"], str) or re.fullmatch(r"[0-9a-f]{40}", record["sha"]) is None:
            refuse("claim_sha_invalid", "delivery claim sha must be exactly 40 lowercase hex characters")
        repo_path = record["repo_path"]
        if (
            not isinstance(repo_path, str)
            or not 1 <= len(repo_path) <= 4096
            or _terminal_unsafe(repo_path)
            or not Path(repo_path).is_absolute()
            or any(part in {"", ".", ".."} for part in Path(repo_path).parts)
        ):
            refuse("claim_repo_path_invalid", "delivery claim repo_path must be one canonical absolute path")
        bank = record["bank"]
        if bank != "discover":
            if not isinstance(bank, list) or not 1 <= len(bank) <= 128:
                refuse("claim_bank_invalid", "delivery claim bank must be discover or a bounded module list")
            module_pattern = re.compile(
                r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z"
            )
            if any(
                not isinstance(module, str)
                or len(module) > 256
                or module_pattern.fullmatch(module) is None
                for module in bank
            ) or bank != list(dict.fromkeys(bank)):
                refuse("claim_bank_invalid", "delivery claim bank modules must be unique import names")
        declared = record["declared"]
        if not isinstance(declared, dict) or set(declared) != {"ran", "result"}:
            refuse("claim_declared_invalid", "delivery claim declared result must name ran and result")
        ran = _json_integer(declared.get("ran"))
        if ran is None or not 0 <= ran <= 10_000_000:
            refuse("claim_declared_invalid", "delivery claim ran count is outside its v0 bounds")
        _enum(declared.get("result"), {"OK", "FAILED"}, "claim_declared_result", refuse)
        artifacts = record["artifacts"]
        if not isinstance(artifacts, list) or len(artifacts) > 256:
            refuse("claim_artifacts_invalid", "delivery claim artifacts must be a bounded list")
        artifact_paths: list[str] = []
        for artifact in artifacts:
            if not isinstance(artifact, dict) or set(artifact) != {"path", "sha256"}:
                refuse("claim_artifacts_invalid", "each claimed artifact must name path and sha256")
            path = artifact["path"]
            if (
                not isinstance(path, str)
                or not 1 <= len(path) <= 1024
                or _terminal_unsafe(path)
                or path.startswith("/")
                or any(part in {"", ".", ".."} for part in path.split("/"))
            ):
                refuse("claim_artifact_path_invalid", "claimed artifact path must stay repository-relative")
            _sha256(artifact["sha256"], "claim_artifact_sha256", refuse)
            artifact_paths.append(path)
        if artifact_paths != list(dict.fromkeys(artifact_paths)):
            refuse("claim_artifacts_invalid", "claimed artifact paths must be unique")
        _record_ref(record["note_ref"], "msg-", "note_ref", refuse)
        integer("deadline_seconds", 1, 3600)
    elif kind == "verification_receipt":
        _record_ref(record["claim_id"], "delivery-claim-", "claim_id", refuse)
        ident("verifier")
        _enum(
            record["outcome"],
            {"verified_match", "verified_mismatch", "verification_unrunnable"},
            "verification_outcome",
            refuse,
        )
        reason = record["reason_code"]
        if reason is not None:
            _enum(
                reason,
                {
                    "sha_absent", "sha_unbanked", "repository_invalid",
                    "scratch_reuse_refused", "checkout_failure",
                    "bank_module_unresolved", "deadline_exceeded",
                    "test_output_unparseable", "checkout_dirty",
                    "cleanup_failed",
                },
                "verification_reason_code",
                refuse,
            )
        _bounded_string(record["remedy"], 0, 2048, "verification_remedy", refuse)
        runner_argv = record["runner_argv"]
        if not isinstance(runner_argv, list) or len(runner_argv) > 260:
            refuse("verification_runner_invalid", "verification runner argv is out of bounds")
        for argument in runner_argv:
            _bounded_string(argument, 1, 4096, "verification_runner_argument", refuse)
        if not isinstance(record["python_version"], str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", record["python_version"]) is None:
            refuse("verification_python_version_invalid", "verification python version is not canonical")
        repo_path = record["repo_path"]
        if not isinstance(repo_path, str) or not Path(repo_path).is_absolute() or _terminal_unsafe(repo_path):
            refuse("verification_repo_path_invalid", "verification repo path must be absolute")
        if not isinstance(record["wall_time_seconds"], str) or re.fullmatch(r"[0-9]+\.[0-9]{6}", record["wall_time_seconds"]) is None:
            refuse("verification_wall_time_invalid", "verification wall time must be canonical seconds")
        _enum(record["unchecked_scope"], {"none", "claimed_bank_only"}, "unchecked_scope", refuse)
        output_sha256 = record["output_sha256"]
        if output_sha256 is not None:
            _sha256(output_sha256, "output_sha256", refuse)
        claim = record["claim"]
        normalized_claim = validate_record(
            claim, expected_tenant, frozenset({"delivery_claim"}), integrity=integrity
        )
        if normalized_claim["id"] != record["claim_id"] or normalized_claim["repo_path"] != repo_path:
            refuse("verification_claim_binding_invalid", "verification receipt does not bind its exact claim")
        measurement = record["measurement"]
        if measurement is not None:
            if not isinstance(measurement, dict) or set(measurement) != {
                "declared", "artifacts", "returncode", "output_sha256"
            }:
                refuse("verification_measurement_invalid", "verification measurement fields are malformed")
            measured_declared = measurement["declared"]
            if not isinstance(measured_declared, dict) or set(measured_declared) != {"ran", "result"}:
                refuse("verification_measurement_invalid", "measured test result is malformed")
            measured_ran = _json_integer(measured_declared.get("ran"))
            if measured_ran is None or not 0 <= measured_ran <= 10_000_000:
                refuse("verification_measurement_invalid", "measured test count is out of bounds")
            _enum(measured_declared.get("result"), {"OK", "FAILED"}, "verification_measured_result", refuse)
            returncode = _json_integer(measurement["returncode"])
            if returncode is None or not -255 <= returncode <= 255:
                refuse("verification_measurement_invalid", "runner return code is out of bounds")
            _sha256(measurement["output_sha256"], "output_sha256", refuse)
            measured_artifacts = measurement["artifacts"]
            if not isinstance(measured_artifacts, list) or len(measured_artifacts) > 256:
                refuse("verification_measurement_invalid", "measured artifacts are out of bounds")
            for artifact in measured_artifacts:
                if not isinstance(artifact, dict) or set(artifact) != {"path", "present", "sha256"}:
                    refuse("verification_measurement_invalid", "measured artifact fields are malformed")
                _bounded_string(artifact["path"], 1, 1024, "measured_artifact_path", refuse)
                if type(artifact["present"]) is not bool:
                    refuse("verification_measurement_invalid", "measured artifact presence must be boolean")
                if artifact["present"]:
                    _sha256(artifact["sha256"], "measured_artifact_sha256", refuse)
                elif artifact["sha256"] is not None:
                    refuse("verification_measurement_invalid", "absent measured artifact cannot have a digest")
        scratch = record["scratch"]
        if not isinstance(scratch, dict) or set(scratch) != {"path", "created", "destroyed"}:
            refuse("verification_scratch_invalid", "verification scratch testimony is malformed")
        if not isinstance(scratch["path"], str) or not Path(scratch["path"]).is_absolute():
            refuse("verification_scratch_invalid", "verification scratch path must be absolute")
        if type(scratch["created"]) is not bool or type(scratch["destroyed"]) is not bool:
            refuse("verification_scratch_invalid", "verification scratch states must be boolean")
        if record["outcome"] == "verification_unrunnable":
            if reason is None:
                refuse("verification_reason_code_invalid", "unrunnable verification requires a reason")
        elif reason is not None or measurement is None:
            refuse("verification_outcome_invalid", "completed verification cannot carry an unrunnable reason")


def _validate_journal_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "bus_epoch_recovery_receipt":
        ident("actor")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if not isinstance(record["request_id"], str) or re.fullmatch(_UUID7, record["request_id"]) is None:
            refuse("request_id_invalid", "recovery request must be the original UUIDv7 coordinate")
        if not isinstance(record["roll_receipt_id"], str) or re.fullmatch(
            "bus-epoch-roll-receipt-" + _UUID7, record["roll_receipt_id"]
        ) is None:
            refuse("roll_receipt_id_invalid", "recovery must bind one original roll receipt")
        if record["direction"] != "rollback":
            refuse("direction_invalid", "recovery receipt must record rollback")
        if record["reason_code"] != "live_epoch_extended":
            refuse("reason_code_invalid", "recovery receipt must name live epoch extension")
        archive_path = record["archive_path"]
        if (
            not isinstance(archive_path, str)
            or not 1 <= len(archive_path) <= 4096
            or not Path(archive_path).is_absolute()
            or _terminal_unsafe(archive_path)
        ):
            refuse("archive_path_invalid", "archive path must be bounded absolute terminal-safe text")
        for field in ("archive_sha256", "observed_live_sha256"):
            _sha256(record[field], field, refuse)
    elif kind == "bus_epoch_roll_receipt":
        if "automatic" in record:
            _automatic_epoch_decision(record["automatic"], record["timestamp"], refuse)
        archive_path = record["archive_path"]
        if (
            not isinstance(archive_path, str)
            or not 1 <= len(archive_path) <= 4096
            or not Path(archive_path).is_absolute()
            or _terminal_unsafe(archive_path)
        ):
            refuse(
                "archive_path_invalid",
                "archive path must be bounded absolute terminal-safe text",
            )
        ident("actor")
        _bounded_string(
            record["idempotency_key"], 1, 128, "idempotency_key", refuse
        )
        if record["invalidated_followers"] != [
            "tail_followers", "waiters", "monitors"
        ]:
            refuse(
                "invalidated_followers_invalid",
                "epoch roll receipt must name the complete invalidated follower classes",
            )
        ident("epoch_id")
        _sha256(record["archive_sha256"], "archive_sha256", refuse)
        integer("archive_file_count", 1, 2**63 - 1)
        span = record["span"]
        if not isinstance(span, dict) or set(span) != {"byte_start", "byte_end"}:
            refuse("span_invalid", "epoch byte span fields are invalid")
        if span.get("byte_start") != 0 or isinstance(span.get("byte_start"), bool):
            refuse("span_invalid", "epoch byte span must start at zero")
        byte_end = span.get("byte_end")
        if (
            not isinstance(byte_end, int)
            or isinstance(byte_end, bool)
            or not 0 <= byte_end <= 2**63 - 1
        ):
            refuse("span_invalid", "epoch byte span end is outside its bounds")
        plane_counts = record["plane_counts"]
        if not isinstance(plane_counts, dict) or set(plane_counts) != {
            "events", "deliveries", "acks"
        }:
            refuse("plane_counts_invalid", "epoch plane count fields are invalid")
        if any(
            not isinstance(plane_counts[plane], int)
            or isinstance(plane_counts[plane], bool)
            or not 0 <= plane_counts[plane] <= 2**63 - 1
            for plane in ("events", "deliveries", "acks")
        ):
            refuse("plane_counts_invalid", "epoch plane counts are outside their bounds")
        if plane_counts["events"] != 1:
            refuse(
                "plane_counts_invalid",
                "epoch roll archives exactly one events ledger",
            )
        if sum(plane_counts.values()) != record["archive_file_count"]:
            refuse(
                "plane_counts_invalid",
                "epoch plane counts must equal the archive file count",
            )
    elif kind == "epoch_history_commit":
        from .archive_catalog import validate_commit_fields
        ident("actor")
        validate_commit_fields(record, refuse)
    elif kind == "epoch_archive_removal":
        ident("actor")
        _bounded_string(record["epoch_id"], 1, 256, "epoch_id", refuse)
        _bounded_string(record["archive_path"], 1, 4096, "archive_path", refuse)
        _sha256(record["archive_sha256"], "archive_sha256", refuse)
        _sha256(record["object_sha256"], "object_sha256", refuse)
        if record["trigger"] not in {"send", "present", "drain", "retract", "ack", "stop_poll"}:
            refuse("removal_trigger_invalid", "archive removal trigger is unknown")
    elif kind == "ledger_repair_receipt":
        if record["ledger"] != "events.jsonl":
            refuse("repair_ledger_invalid", "repair receipt must select events.jsonl")
        _bounded_string(record["record_id"], 1, 256, "record_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        for field in (
            "original_digest", "repaired_digest", "quarantine_digest",
        ):
            _sha256(record[field], field, refuse)
        quarantine_path = record["quarantine_path"]
        if (
            not isinstance(quarantine_path, str)
            or not 1 <= len(quarantine_path) <= 4096
            or not Path(quarantine_path).is_absolute()
            or _terminal_unsafe(quarantine_path)
        ):
            refuse(
                "quarantine_path_invalid",
                "quarantine path must be bounded absolute terminal-safe text",
            )
        replaced = record["replaced_inode"]
        if not isinstance(replaced, dict) or set(replaced) != {"before", "after", "changed"}:
            refuse("replaced_inode_invalid", "replaced inode fact has invalid fields")
        coordinates = []
        for position in ("before", "after"):
            coordinate = replaced[position]
            if not isinstance(coordinate, dict) or set(coordinate) != {"device", "inode"}:
                refuse("replaced_inode_invalid", "inode coordinate has invalid fields")
            if any(
                not isinstance(coordinate[field], int)
                or isinstance(coordinate[field], bool)
                or coordinate[field] < 0
                for field in ("device", "inode")
            ):
                refuse("replaced_inode_invalid", "inode coordinates must be nonnegative integers")
            coordinates.append((coordinate["device"], coordinate["inode"]))
        if replaced["changed"] is not True or coordinates[0] == coordinates[1]:
            refuse("replaced_inode_invalid", "repair receipt must prove an inode replacement")
        if record["invalidated_followers"] != ["tail_followers", "waiters", "monitors"]:
            refuse(
                "invalidated_followers_invalid",
                "repair receipt must name the complete invalidated follower classes",
            )


def _validate_delivery_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind == "message_retracted":
        _record_ref(record["retracted_message_id"], "msg-", "retracted_message_id", refuse)
        _opaque_identifier(record["worker_session_id"], "worker_session_id", refuse)
        _enum(
            record["reason"],
            {"sent_in_error", "superseded_by_correction", "stale_recipient", "security_scrub"},
            "reason",
            refuse,
        )
        _opaque_identifier(record["author"], "author", refuse)
    elif kind == "denial_receipt":
        if not isinstance(record["attempt_id"], str) or re.fullmatch("attempt-" + _UUID7, record["attempt_id"]) is None:
            refuse("attempt_id_invalid", "attempt id must be UUIDv7")
        _bounded_string(record["claimed_sender"], 1, 64, "claimed_sender", refuse)
        _bounded_string(record["claimed_recipient"], 1, 64, "claimed_recipient", refuse)
        _enum(record["reason_code"], {"unknown_sender", "unknown_recipient", "idempotency_conflict", "reply_to_unknown", "reply_to_parties_mismatch"}, "reason_code", refuse)
        if "detail" in record:
            _denial_detail(record["detail"], record["reason_code"], refuse)
    elif kind == "consumption_receipt":
        ident("recipient")
        _record_ref(record["message_id"], "msg-", "message_id", refuse)
        _record_ref(record["ack_receipt_id"], "ack-", "ack_receipt_id", refuse)
        from .wake_control import validate_session_id
        for field in ("acting_session_id", "worker_session_id"):
            if record[field] is not None or field == "acting_session_id":
                try:
                    validate_session_id(record[field])
                except ProtocolRefusal:
                    refuse("consumption_session_invalid", "consumption session is invalid")
        _enum(record["source"], {"explicit", "work_complete"}, "source", refuse)
        if record["source"] == "work_complete":
            _record_ref(record["work_item_id"], "work-", "work_item_id", refuse)
        elif record["work_item_id"] is not None:
            refuse("consumption_work_invalid", "explicit consumption cannot name a work item")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("consumption_key_invalid", "consumption key is terminal-unsafe")
    elif kind in ("ack_receipt", "delivery_receipt", "delivered_unpresented"):
        ident("recipient")
        if kind == "ack_receipt" and normalized_version == 1:
            _opaque_identifier(record["acting_session_id"], "acting_session_id", refuse)
            if _terminal_unsafe(record["acting_session_id"]):
                refuse("acting_session_id_invalid", "acting session is terminal-unsafe")
            if "node_lease_state_at_ack" in record:
                lease_id = record["node_lease_id"]
                lease_expiry = record["node_lease_expires_at"]
                lease_state = record["node_lease_state_at_ack"]
                _enum(
                    lease_state,
                    {"not_leased", "active", "expired", "retired"},
                    "node_lease_state_at_ack",
                    refuse,
                )
                if lease_state == "not_leased":
                    if lease_id is not None or lease_expiry is not None:
                        refuse(
                            "ack_lease_state_invalid",
                            "not-leased acknowledgment cannot name lease coordinates",
                        )
                else:
                    _record_ref(lease_id, "lease-", "node_lease_id", refuse)
                    if lease_state in {"active", "expired"}:
                        _timestamp_value(lease_expiry, "node_lease_expires_at", refuse)
                    elif lease_expiry is not None:
                        refuse(
                            "ack_lease_state_invalid",
                            "retired lease acknowledgment cannot name an expiry",
                        )
        items = record["item_ids"]
        minimum = 1 if kind == "ack_receipt" else 0
        if not isinstance(items, list) or not minimum <= len(items) <= 1000 or any(not isinstance(item, str) or re.fullmatch("msg-" + _UUID7, item) is None for item in items) or len(set(items)) != len(items):
            refuse("item_ids_invalid", "item_ids violate the v0 message-id set contract")
        if kind in ("delivery_receipt", "delivered_unpresented"):
            integer("presentation_count", 1, 2**63 - 1)
        if kind == "delivery_receipt" and normalized_version == 1:
            diagnostic = record["claude_inbox"]
            if not isinstance(diagnostic, dict) or set(diagnostic) != {
                    "acting_session_id", "policy_source", "fallbacks"}:
                refuse("claude_inbox_evidence_invalid", "delivery fallback needs closed exact-session testimony")
            session = diagnostic["acting_session_id"]
            if not isinstance(session, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", session) is None or session.casefold() in {"all", "global"}:
                refuse("claude_inbox_evidence_invalid", "delivery fallback session is invalid")
            if diagnostic["policy_source"] != "readable_settings_files":
                refuse("claude_inbox_evidence_invalid", "fallback policy provenance must name readable settings files")
            fallbacks = diagnostic["fallbacks"]
            if not isinstance(fallbacks, list) or not 1 <= len(fallbacks) <= len(items):
                refuse("claude_inbox_evidence_invalid", "delivery fallback must name a nonempty subset of delivered mail")
            seen = set()
            for fallback in fallbacks:
                if not isinstance(fallback, dict) or set(fallback) != {"item_id", "code"}:
                    refuse("claude_inbox_evidence_invalid", "each fallback needs only its item and typed reason")
                item = fallback["item_id"]
                if not isinstance(item, str) or item not in items or item in seen:
                    refuse("claude_inbox_evidence_invalid", "fallback must name a unique delivered item")
                seen.add(item)
                _enum(fallback["code"], {"claude_inbox_unavailable", "claude_inbox_held",
                    "claude_inbox_refused", "claude_inbox_unverified_version", "claude_inbox_unconfirmed"},
                    "claude_inbox_fallback_code", refuse)
        if kind == "delivery_receipt" and "bridge_publication" in record:
            proof = record["bridge_publication"]
            if not isinstance(proof, dict) or set(proof) != {
                "invocation_id", "acting_session_id", "workspace", "output_digest"
            }:
                refuse("bridge_publication_invalid", "bridge publication needs its exact closed testimony fields")
            _record_ref(proof["invocation_id"], "bridge-publication-", "invocation_id", refuse)
            session = proof["acting_session_id"]
            if not isinstance(session, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", session) is None or session.casefold() in {"all", "global"}:
                refuse("bridge_publication_invalid", "bridge publication session is not an exact safe session")
            if normalized_version == 1 and record["claude_inbox"]["acting_session_id"] != session:
                refuse("claude_inbox_evidence_invalid", "fallback session differs from its native publication")
            workspace = proof["workspace"]
            _bounded_string(workspace, 1, 4096, "bridge_publication.workspace", refuse)
            if _terminal_unsafe(workspace) or not Path(workspace).is_absolute() or workspace.startswith("//") or str(Path(workspace)) != workspace or ".." in Path(workspace).parts:
                refuse("bridge_publication_invalid", "bridge publication workspace is not a normalized absolute path")
            _sha256(proof["output_digest"], "bridge_publication.output_digest", refuse)
            if not items:
                refuse("bridge_publication_invalid", "bridge publication must name its nonempty exact envelope batch")
        if kind == "delivered_unpresented":
            evidence = record["presenter_evidence"]
            if not isinstance(evidence, dict) or set(evidence) != {"shown", "reason", "sources"}:
                refuse("presenter_evidence_invalid", "presenter evidence must have exactly shown, reason and sources")
            if not isinstance(evidence["shown"], bool) or evidence["shown"]:
                refuse("presenter_evidence_invalid", "an unpresented delivery cannot show its presenter alive")
            _bounded_string(evidence["reason"], 1, 128, "presenter_evidence.reason", refuse)
            if _terminal_unsafe(evidence["reason"]) or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", evidence["reason"]) is None:
                refuse("presenter_evidence_invalid", "presenter evidence reason must be a bounded code")
            sources = evidence["sources"]
            if not isinstance(sources, list) or len(sources) > 16:
                refuse("presenter_evidence_invalid", "presenter evidence sources exceed their bound")
            for source in sources:
                if not isinstance(source, dict) or set(source) != {"path", "record_id"}:
                    refuse("presenter_evidence_invalid", "presenter evidence source must name only path and record_id")
                _bounded_string(source["path"], 1, 4096, "presenter_evidence.source.path", refuse)
                if _terminal_unsafe(source["path"]):
                    refuse("presenter_evidence_invalid", "presenter evidence source path is terminal-unsafe")
                if source["record_id"] is not None:
                    _bounded_string(source["record_id"], 1, 512, "presenter_evidence.source.record_id", refuse)
                    if _terminal_unsafe(source["record_id"]):
                        refuse("presenter_evidence_invalid", "presenter evidence source receipt is terminal-unsafe")


def _validate_hold_and_presentation_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind == "wake_hold_receipt":
        if "selection_reason" in record and record["selection_reason"] != "holder_released":
            refuse("wake_hold_decision_digest_invalid", "release selection must name holder_released")
        if normalized_version == 4:
            import base64
            import binascii

            mask = record["inbound_hold_mask"]
            valid = False
            if isinstance(mask, str) and 4 <= len(mask) <= 16668:
                try:
                    raw = base64.b64decode(mask, validate=True)
                    valid = 1 <= len(raw) <= 12500 and any(raw) and base64.b64encode(raw).decode("ascii") == mask
                except (ValueError, binascii.Error):
                    pass
            if not valid:
                refuse("wake_hold_decision_digest_invalid", "inbound hold mask must be bounded canonical base64")
        if normalized_version == 3:
            carried = record["carried_from"]
            if not isinstance(carried, dict) or set(carried) != {"hold_id", "roll_receipt_id"}:
                refuse("wake_hold_carried_from_invalid", "carried hold requires its exact predecessor and roll")
            _record_ref(carried["hold_id"], "wake-hold-", "carried_from.hold_id", refuse)
            _record_ref(carried["roll_receipt_id"], "bus-epoch-roll-receipt-", "carried_from.roll_receipt_id", refuse)
        ident("recipient")
        session = record["worker_session_id"]
        if session is not None:
            _opaque_identifier(session, "worker_session_id", refuse)
            if _terminal_unsafe(session):
                refuse("worker_session_id_invalid", "worker session is terminal-unsafe")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
        integer("limit", 1, 1000)
        items = record["item_ids"]
        if (
            not isinstance(items, list) or not 1 <= len(items) <= 1000
            or any(not isinstance(item, str) or re.fullmatch("msg-" + _UUID7, item) is None for item in items)
            or len(set(items)) != len(items)
        ):
            refuse("item_ids_invalid", "wake hold item_ids must be a nonempty unique message-id list")
        for field in (
            "event_prefix_digest", "delivery_prefix_digest", "acknowledgment_prefix_digest",
            "decision_digest",
        ):
            _sha256(record[field], field, refuse)
        # A roll-minted v3 row retains the original decision's digest as
        # testimony; its new physical prefix axes are validated by the reader.
        if normalized_version != 3 and record["decision_digest"] != wake_hold_decision_digest(record):
            refuse("wake_hold_decision_digest_invalid", "decision_digest must cover wake hold semantics")
    elif kind == "cursor_presentation_receipt":
        _record_ref(record["batch_id"], "cursor-presentation-", "batch_id", refuse)
        ident("node_id")
        from .wake_control import validate_session_id
        try:
            validate_session_id(record["acting_session_id"])
        except ProtocolRefusal:
            refuse("acting_session_id_invalid", "presentation requires one native session identity")
        workspace = record["workspace"]
        _bounded_string(workspace, 1, 4096, "workspace", refuse)
        if (
            _terminal_unsafe(workspace) or not workspace.startswith("/")
            or (workspace != "/" and any(component in ("", ".", "..") for component in workspace[1:].split("/")))
        ):
            refuse("workspace_invalid", "presentation workspace must be canonical absolute terminal-safe text")
        _record_ref(record["consent_receipt_id"], "codex-wait-consent-", "consent_receipt_id", refuse)
        _enum(record["harness"], {"cursor", "codex"}, "harness", refuse)
        if record["claim_receipt_id"] is None:
            if record["harness"] != "cursor":
                refuse("claim_receipt_id_invalid", "only Cursor testimony may omit its native claim receipt")
        else:
            _record_ref(record["claim_receipt_id"], "codex-wait-session-", "claim_receipt_id", refuse)
        epoch = record["epoch_anchor"]
        if not isinstance(epoch, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", epoch) is None:
            refuse("epoch_anchor_invalid", "epoch anchor must be bounded safe identity text")
        _enum(record["phase"], {"prepared", "flushed"}, "phase", refuse)
        items = record["item_ids"]
        if (
            not isinstance(items, list) or not 1 <= len(items) <= 1000
            or any(not isinstance(item, str) or re.fullmatch("msg-" + _UUID7, item) is None for item in items)
            or len(set(items)) != len(items)
        ):
            refuse("item_ids_invalid", "presentation requires ordered unique exact message IDs")
        for field in ("event_prefix_digest", "delivery_prefix_digest", "acknowledgment_prefix_digest", "output_digest"):
            _sha256(record[field], field, refuse)
        delivery = record["delivery_receipt_id"]
        if record["phase"] == "prepared":
            if delivery is not None:
                refuse("delivery_receipt_id_invalid", "prepared presentation has no delivery receipt")
        elif not isinstance(delivery, str) or re.fullmatch(r"(?:delivery-|wake-hold-)" + _UUID7, delivery) is None:
            refuse("delivery_receipt_id_invalid", "flushed presentation requires its exact native delivery receipt")
    elif kind in {"stop_hold_receipt", "send_readiness_observation"}:
        if normalized_version != 1:
            refuse("schema_version_invalid", "readiness testimony requires version one")
        from .readiness_contract import validate_readiness_record
        validate_readiness_record(record, refuse)


def _validate_seat_receipts(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    normalized_version = checks.normalized_version
    integrity = checks.integrity
    expected_tenant = checks.expected_tenant
    if kind == "seat_teardown_epoch_verification":
        _teardown_epoch_verification(record, refuse)
    elif kind == "epoch_carry_verification":
        _epoch_carry_verification(record, refuse)
    elif kind == "seat_teardown_receipt":
        if normalized_version not in {1, 2, 3}:
            refuse("schema_version_invalid", "teardown receipts require version one, two or three")
        if normalized_version == 3:
            cutoff = record["inbound_hold_cutoff"]
            if (not isinstance(cutoff, dict) or set(cutoff) != {"count", "digest"}
                    or type(cutoff["count"]) is not int or not 1 <= cutoff["count"] <= 100000):
                refuse("seat_teardown_record_invalid", "inbound hold cutoff is not a bounded prefix proof")
            _sha256(cutoff["digest"], "inbound_hold_cutoff.digest", refuse)
        for field in ("node_id", "envelope_recipient"):
            _identifier(record[field]) or refuse("node_id_invalid", field + " must be an identifier")
        for field, maximum in (("acting_session_id", 256), ("home", 4096), ("workspace", 4096), ("repo", 256), ("doc", 1024), ("report_note", 1024), ("idempotency_key", 128)):
            _bounded_string(record[field], 1, maximum, field, refuse)
            if _terminal_unsafe(record[field]):
                refuse("seat_teardown_record_invalid", field + " is terminal-unsafe")
        if not Path(record["home"]).is_absolute() or str(Path(record["home"]) / "repo") != record["workspace"]:
            refuse("seat_teardown_record_invalid", "workspace must be HOME/repo")
        for field in ("coordinate_digest", "workspace_map_digest"):
            if not isinstance(record[field], str) or re.fullmatch(r"[0-9a-f]{64}", record[field]) is None:
                refuse("seat_teardown_record_invalid", field + " must be a SHA-256 digest")
        if not isinstance(record["pushed_tip"], str) or re.fullmatch(r"[0-9a-f]{40}", record["pushed_tip"]) is None:
            refuse("seat_teardown_record_invalid", "report tip must be a full Git SHA")
        _enum(record["step"], {"started", "paused", "reported", "completed"}, "step", refuse)
        for field, prefix in (("started_receipt_id", "seat-teardown-"), ("claim_receipt_id", "codex-wait-session-"), ("consent_receipt_id", "codex-wait-consent-")):
            _record_ref(record[field], prefix, field, refuse)
        for field, prefix in (("pause_receipt_id", "wake-control-"), ("envelope_id", "msg-")):
            if record[field] is not None:
                _record_ref(record[field], prefix, field, refuse)
        def prefix(value, label, native_prefix=None):
            if not isinstance(value, dict) or set(value) != {"count", "last_id", "digest"}:
                refuse("seat_teardown_record_invalid", label + " is not a closed prefix proof")
            count = value["count"]
            if type(count) is not int or not 0 <= count <= 100000:
                refuse("seat_teardown_record_invalid", label + " count is outside native ledger bounds")
            _sha256(value["digest"], label + ".digest", refuse)
            last = value["last_id"]
            if count == 0:
                if last is not None:
                    refuse("seat_teardown_record_invalid", label + " empty prefix must have null last ID")
            else:
                _bounded_string(last, 1, 128, label + ".last_id", refuse)
                if _terminal_unsafe(last):
                    refuse("seat_teardown_record_invalid", label + " last ID is terminal-unsafe")
                if native_prefix is not None:
                    _record_ref(last, native_prefix, label + ".last_id", refuse)
        if normalized_version == 1:
            for field in ("event_cutoff_ids", "ack_receipt_ids", "wake_cutoff_ids"):
                items = record[field]
                if not isinstance(items, list) or len(items) > 10000 or any(not isinstance(item, str) or len(item) > 128 or _terminal_unsafe(item) for item in items) or len(items) != len(set(items)):
                    refuse("seat_teardown_record_invalid", field + " is not a bounded unique native prefix")
        else:
            prefix(record["event_cutoff"], "event_cutoff")
            prefix(record["wake_cutoff"], "wake_cutoff", "wake-control-")
        refs = record["ack_cutoff_refs"]
        if not isinstance(refs, list) or not 1 <= len(refs) <= 1000:
            refuse("seat_teardown_record_invalid", "ACK cutoff scopes are absent or out of bounds")
        scopes = []
        flattened = []
        for item in refs:
            expected = {"worker_session_id", "receipt_ids" if normalized_version == 1 else "prefix"}
            if not isinstance(item, dict) or set(item) != expected:
                refuse("seat_teardown_record_invalid", "ACK cutoff scope is malformed")
            if item["worker_session_id"] is not None:
                _opaque_identifier(item["worker_session_id"], "worker_session_id", refuse)
            scopes.append(item["worker_session_id"])
            if normalized_version == 1:
                if not isinstance(item["receipt_ids"], list):
                    refuse("seat_teardown_record_invalid", "ACK cutoff scope is malformed")
                for identity in item["receipt_ids"]:
                    _record_ref(identity, "ack-", "receipt_ids", refuse)
                flattened.extend(item["receipt_ids"])
            else:
                prefix(item["prefix"], "ack_cutoff_refs.prefix", "ack-")
        if len(scopes) != len(set(scopes)) or None not in scopes or (
                normalized_version == 1 and flattened != record["ack_receipt_ids"]):
            refuse("seat_teardown_record_invalid", "ACK cutoff scopes are duplicated or omit native references")
        if normalized_version >= 2 and (
                type(record["ack_scope_count"]) is not int or record["ack_scope_count"] != len(refs)):
            refuse("seat_teardown_record_invalid", "ACK scope count differs from native scope inventory")
        if not isinstance(record["pause_intent"], dict):
            refuse("seat_teardown_record_invalid", "pause intent must be exact native evidence")
        try:
            validate_record(record["pause_intent"], expected_tenant, {"wake_control_receipt"}, integrity=integrity)
        except ProtocolRefusal:
            refuse("seat_teardown_record_invalid", "pause intent is malformed")
        if record["step"] != "started" and record["pause_receipt_id"] != record["pause_intent"]["id"]:
            refuse("seat_teardown_record_invalid", "phase lacks its exact native pause reference")
        if record["step"] in {"reported", "completed"} and record["envelope_id"] is None:
            refuse("seat_teardown_record_invalid", "report phase lacks native envelope")
        if record["step"] == "started" and (record["pause_receipt_id"] is not None or record["envelope_id"] is not None):
            refuse("seat_teardown_record_invalid", "started phase cannot claim native effects")
        if record["step"] == "paused" and record["envelope_id"] is not None:
            refuse("seat_teardown_record_invalid", "paused phase cannot claim a report")
        activity_fields = {"workspace_set", "worktrees", "native_jobs", "native_unknown", "native_roots", "exempt_ancestry", "native_scope"}
        if not isinstance(record["activity"], dict) or not activity_fields <= set(record["activity"]) <= activity_fields | {"native_host_workers", "retired_waiters"} or any(not isinstance(record["activity"][f], list) for f in ("workspace_set", "worktrees", "native_jobs", "native_unknown", "native_roots", "exempt_ancestry")):
            refuse("seat_teardown_record_invalid", "activity testimony is malformed")
        scope = record["activity"]["native_scope"]
        if (not isinstance(scope, dict) or set(scope) != {"population", "uid"} or
                scope["population"] != "invoking_uid" or type(scope["uid"]) is not int or
                not 0 <= scope["uid"] <= 4294967295):
            refuse("seat_teardown_record_invalid", "activity native scope must identify the invoking UID")
        if not record["activity"]["workspace_set"] or record["workspace"] not in record["activity"]["workspace_set"] or record["activity"]["native_jobs"]:
            refuse("seat_teardown_record_invalid", "activity testimony lacks primary or has native jobs")
        activity = record["activity"]
        for field, bound in (("native_host_workers", 100000), ("retired_waiters", 1)):
            process_rows = activity.get(field, [])
            if not isinstance(process_rows, list) or len(process_rows) > bound:
                refuse("seat_teardown_record_invalid", "native process testimony exceeds its bound")
            process_ids = []
            for item in process_rows:
                fields = {"pid", "process_start_epoch", "executable", "reason"} if field == "native_host_workers" else {
                    "pid", "process_start_epoch", "invocation_id", "start_receipt_id", "exit_receipt_id", "reason"}
                zcode_host = (field == "native_host_workers" and isinstance(item, dict) and
                    item.get("reason") == "zcode_declared_session_host")
                if zcode_host and normalized_version == 2:
                    fields = fields | {"declaring_source"}
                if (not isinstance(item, dict) or set(item) != fields or
                        type(item["pid"]) is not int or not 0 < item["pid"] <= 2147483647 or
                        type(item["process_start_epoch"]) not in (int, float) or
                        not 0 < item["process_start_epoch"] <= 253402300799 or
                        not math.isfinite(item["process_start_epoch"])):
                    refuse("seat_teardown_record_invalid", "native process identity lacks bounded PID and birth")
                process_ids.append(item["pid"])
                if field == "native_host_workers":
                    executable = item["executable"]
                    if ((item["reason"] != "cursor_managed_agent_exact_workspace" and
                            not (zcode_host and normalized_version == 2)) or
                            not isinstance(executable, str) or not 1 <= len(executable) <= 4096 or
                            _terminal_unsafe(executable) or not Path(executable).is_absolute() or
                            str(Path(executable)) != executable or ".." in Path(executable).parts):
                        refuse("seat_teardown_record_invalid", "host attribution lacks a named managed executable")
                    if zcode_host:
                        source = item["declaring_source"]
                        if (not isinstance(source, dict) or
                                not isinstance(source.get("kind"), str) or
                                source.get("kind") not in {"binding", "bundle", "config"} or
                                set(source) != ({"kind", "path", "server"} if source.get("kind") == "config"
                                                else {"kind", "path"})):
                            refuse("seat_teardown_record_invalid", "host attribution lacks its exact declaring source")
                        path = source["path"]
                        if (not isinstance(path, str) or not 1 <= len(path) <= 4096 or
                                _terminal_unsafe(path) or not Path(path).is_absolute() or
                                str(Path(path)) != path or path.startswith("//") or
                                ".." in Path(path).parts or
                                (source["kind"] == "bundle" and Path(path).suffix != ".app")):
                            refuse("seat_teardown_record_invalid", "host declaring source path is not canonical")
                        if source["kind"] == "config" and (
                                not isinstance(source["server"], str) or not 1 <= len(source["server"]) <= 256 or
                                _terminal_unsafe(source["server"])):
                            refuse("seat_teardown_record_invalid", "host declaring server is not bounded and terminal-safe")
                else:
                    if item["reason"] != "teardown_requested" or item["invocation_id"] != item["start_receipt_id"]:
                        refuse("seat_teardown_record_invalid", "waiter retirement lacks its exact native start")
                    for reference in ("invocation_id", "start_receipt_id", "exit_receipt_id"):
                        _record_ref(item[reference], "stop-hold-", reference, refuse)
                    if item["exit_receipt_id"] == item["start_receipt_id"]:
                        refuse("seat_teardown_record_invalid", "waiter retirement lacks a distinct native exit")
            if process_ids != sorted(set(process_ids)):
                refuse("seat_teardown_record_invalid", "native process identities must be sorted and unique")
        roots = activity["native_roots"]
        if (not 1 <= len(roots) <= 10000 or record["home"] not in roots or
                any(not isinstance(value,str) or not 1 <= len(value) <= 4096 or _terminal_unsafe(value) or not Path(value).is_absolute() or str(Path(value)) != value or ".." in Path(value).parts for value in roots) or roots != sorted(set(roots))):
            refuse("seat_teardown_record_invalid", "native roots must be canonical sorted unique locations including the declared home")
        unknown = activity["native_unknown"]
        if len(unknown) > 100000:
            refuse("seat_teardown_record_invalid", "native UNKNOWN cutoff exceeds its process bound")
        pids = []
        for item in unknown:
            if (not isinstance(item,dict) or set(item) != {"pid", "reason", "receipt_ids"} or
                    type(item["pid"]) is not int or not 0 < item["pid"] <= 2147483647 or
                    not isinstance(item["reason"],str) or item["reason"] not in {"cwd_missing", "cwd_unreadable", "cwd_unresolvable"} or item["receipt_ids"] != []):
                refuse("seat_teardown_record_invalid", "successful UNKNOWN testimony requires an unnamed bounded PID and closed reason")
            pids.append(item["pid"])
        if pids != sorted(set(pids)):
            refuse("seat_teardown_record_invalid", "native UNKNOWN PIDs must be sorted and unique")
        workspaces = activity["workspace_set"]
        if len(workspaces) > 10000 or any(not isinstance(value, str) or len(value) > 4096 or _terminal_unsafe(value) or not Path(value).is_absolute() or str(Path(value)) != value or ".." in Path(value).parts for value in workspaces) or workspaces != sorted(set(workspaces)):
            refuse("seat_teardown_record_invalid", "activity workspace inventory is not canonical, sorted and unique")
        observed = []
        for item in activity["worktrees"]:
            if not isinstance(item, dict) or set(item) != {"workspace", "head", "tracked_changes", "untracked_files", "unpushed_commits"}:
                refuse("seat_teardown_record_invalid", "activity workspace row is malformed")
            if not isinstance(item["head"], str) or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", item["head"]) is None or any(item[f] != [] for f in ("tracked_changes", "untracked_files", "unpushed_commits")):
                refuse("seat_teardown_record_invalid", "activity workspace lacks clean, banked HEAD testimony")
            observed.append(item["workspace"])
        if observed != workspaces:
            refuse("seat_teardown_record_invalid", "activity rows differ from the complete workspace inventory")
        ancestry = activity["exempt_ancestry"]
        if not 1 <= len(ancestry) <= 256 or any(type(pid) is not int or pid <= 0 for pid in ancestry) or len(set(ancestry)) != len(ancestry):
            refuse("seat_teardown_record_invalid", "activity ancestry testimony is absent, malformed or duplicated")
        if not isinstance(record["work_evidence"], dict) or set(record["work_evidence"]) != {"work_item_ids", "worker_session_ids", "thread_attachment_ids"} or any(not isinstance(items, list) for items in record["work_evidence"].values()):
            refuse("seat_teardown_record_invalid", "governed work testimony is malformed")
        for field, items in record["work_evidence"].items():
            if len(items) > 10000 or any(not isinstance(item, str) or not 1 <= len(item) <= 128 or _terminal_unsafe(item) for item in items) or len(set(items)) != len(items):
                refuse("seat_teardown_record_invalid", "governed work IDs must be bounded, unique terminal-safe strings")
            if field == "work_item_ids":
                for identity in items:
                    _record_ref(identity, "work-", field, refuse)
            elif field == "thread_attachment_ids":
                for identity in items:
                    _record_ref(identity, "thread-attachment-", field, refuse)
        abandoned = record["abandoned_pause_intents"]
        if not isinstance(abandoned, list) or len(abandoned) > 100 or any(not isinstance(item, dict) or set(item) != {"pause_intent_id", "marker_absent", "receipt_absent", "native_key_absent"} or any(item[f] is not True for f in ("marker_absent", "receipt_absent", "native_key_absent")) for item in abandoned):
            refuse("seat_teardown_record_invalid", "abandoned intents require explicit no-effect proof")
        for item in abandoned:
            _record_ref(item["pause_intent_id"], "wake-control-", "pause_intent_id", refuse)
    elif kind == "seat_board_receipt":
        if normalized_version != 1:
            refuse("schema_version_invalid", "boarding receipts require version one")
        _identifier(record["node_id"]) or refuse("node_id_invalid", "node_id must be an identifier")
        _bounded_string(record["acting_session_id"], 1, 512, "acting_session_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["acting_session_id"]) or _terminal_unsafe(record["idempotency_key"]):
            refuse("seat_board_coordinate_invalid", "boarding identity is terminal-unsafe")
        if not isinstance(record["coordinate_digest"], str) or re.fullmatch(r"[0-9a-f]{64}", record["coordinate_digest"]) is None:
            refuse("seat_board_coordinate_invalid", "boarding coordinate digest is invalid")
        _enum(record["step"], {"started", "armed", "resumed", "drain_started", "completed"}, "step", refuse)
        if record["resume_outcome"] is not None:
            _enum(record["resume_outcome"], {"resumed", "already_active"}, "resume_outcome", refuse)
        for field, prefix in (("arm_receipt_id", "codex-wait-session-"), ("predecessor_receipt_id", "codex-wait-session-"), ("resume_receipt_id", "wake-control-"), ("delivery_receipt_id", "delivery-"), ("ack_receipt_id", "ack-")):
            if record[field] is not None:
                _record_ref(record[field], prefix, field, refuse)
        items = record["item_ids"]
        if not isinstance(items, list) or len(items) > 1000 or any(not isinstance(item, str) for item in items) or len(set(items)) != len(items):
            refuse("seat_board_items_invalid", "boarding items are not a bounded unique batch")
        for item in items:
            _record_ref(item, "msg-", "item_ids", refuse)
        if (record["resume_outcome"] == "resumed" and record["resume_receipt_id"] is None) or (record["resume_outcome"] == "already_active" and record["resume_receipt_id"] is not None):
            refuse("seat_board_step_invalid", "resume outcome does not match its native evidence")
        if record["step"] != "started" and record["arm_receipt_id"] is None:
            refuse("seat_board_step_invalid", "boarding step lacks arm evidence")
        if record["step"] in {"resumed", "drain_started", "completed"} and record["resume_outcome"] is None:
            refuse("seat_board_step_invalid", "boarding step lacks resume evidence")
        if record["step"] == "completed" and items and (record["delivery_receipt_id"] is None or record["ack_receipt_id"] is None):
            refuse("seat_board_step_invalid", "completed batch lacks delivery or acknowledgment evidence")
        if "message_progress" in record:
            progress = record["message_progress"]
            counts = {"delivered", "acknowledged", "consumed"}
            if record["step"] != "completed" or not isinstance(progress, dict):
                refuse("seat_board_progress_invalid", "progress requires a completed exact batch")
            if set(progress) == counts | {"state", "reason_code"}:
                reason = progress["reason_code"]
                if (progress["state"] != "unknown" or not isinstance(reason, str)
                        or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", reason) is None
                        or any(progress[name] is not None for name in counts)):
                    refuse("seat_board_progress_invalid", "unknown batch progress requires a stable reason and null counts")
            elif set(progress) == counts:
                if any(type(value) is not int or not 0 <= value <= len(items) for value in progress.values()):
                    refuse("seat_board_progress_invalid", "batch progress counts are invalid")
                if progress["delivered"] != len(items) or progress["acknowledged"] != len(items):
                    refuse("seat_board_progress_invalid", "completed batch requires delivered and acknowledged counts")
                if progress["consumed"] != 0:
                    refuse("seat_board_progress_invalid", "boarding cannot author ACTED for its newly drained batch")
            else:
                refuse("seat_board_progress_invalid", "progress requires exact counted or unknown fields")
    elif kind == "retired_home_disarm_receipt":
        if normalized_version != 1:
            refuse("schema_version_invalid", "disarm receipts require version one")
        _identifier(record["node_id"]) or refuse("node_id_invalid", "node_id must be an identifier")
        if record["new_home"] is not None:
            _bounded_string(record["new_home"], 1, 1024, "new_home", refuse)
            _terminal_unsafe(record["new_home"]) and refuse("retired_home_disarm_record_invalid", "new_home is terminal-unsafe")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        homes = record["homes_examined"]
        if not isinstance(homes, list) or len(homes) > 64 or any(not isinstance(home, str) for home in homes):
            refuse("retired_home_disarm_record_invalid", "homes_examined is not a bounded list of paths")
        for home in homes:
            _bounded_string(home, 1, 1024, "homes_examined", refuse)
            _terminal_unsafe(home) and refuse("retired_home_disarm_record_invalid", "homes_examined is terminal-unsafe")
        disarmed = record["disarmed"]
        if not isinstance(disarmed, list) or len(disarmed) > 256:
            refuse("retired_home_disarm_record_invalid", "disarmed is not a bounded list")
        for entry in disarmed:
            if not isinstance(entry, dict) or not set(entry) <= {"config", "removed", "commands", "before_sha256", "after_sha256", "outcome"}:
                refuse("retired_home_disarm_record_invalid", "disarmed entry has an unknown field")
            _bounded_string(entry["config"], 1, 1024, "disarmed.config", refuse)
            _terminal_unsafe(entry["config"]) and refuse("retired_home_disarm_record_invalid", "disarmed config is terminal-unsafe")
            removed = entry.get("removed")
            if not isinstance(removed, int) or isinstance(removed, bool) or removed < 0:
                refuse("retired_home_disarm_record_invalid", "disarmed removed must be a non-negative integer")
            commands = entry.get("commands")
            if not isinstance(commands, list) or len(commands) > 256 or any(not isinstance(command, str) for command in commands):
                refuse("retired_home_disarm_record_invalid", "disarmed commands is not a bounded list")
            for command in commands:
                _bounded_string(command, 0, 4096, "disarmed.commands", refuse)
            if entry.get("outcome") is not None:
                _enum(entry["outcome"], {"unreadable"}, "disarmed.outcome", refuse)
                if removed != 0:
                    refuse("retired_home_disarm_record_invalid", "an unreadable config cannot report removals")
            for field in ("before_sha256", "after_sha256"):
                value = entry.get(field)
                if value is not None and (not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None):
                    refuse("retired_home_disarm_record_invalid", field + " must be a sha256 hex digest")
            if (entry.get("before_sha256") is None) != (entry.get("after_sha256") is None):
                refuse("retired_home_disarm_record_invalid", "byte digests stand or fall together")


def _validate_waiter_receipts(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "wake_attempt_receipt":
        ident("node_id")
        _opaque_identifier(record["acting_session_id"], "acting_session_id", refuse)
        if _terminal_unsafe(record["acting_session_id"]):
            refuse("acting_session_id_invalid", "acting session is terminal-unsafe")
        message_session = record["message_worker_session_id"]
        if message_session is not None:
            _opaque_identifier(message_session, "message_worker_session_id", refuse)
            if _terminal_unsafe(message_session):
                refuse("message_worker_session_id_invalid", "message worker session is terminal-unsafe")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
        items = record["item_ids"]
        if (
            not isinstance(items, list) or not 1 <= len(items) <= 1000
            or any(not isinstance(item, str) or re.fullmatch("msg-" + _UUID7, item) is None for item in items)
            or len(set(items)) != len(items)
        ):
            refuse("item_ids_invalid", "wake attempt item_ids must be a nonempty unique message-id list")
        _enum(record["outcome"], {"woke", "queued", "refused"}, "outcome", refuse)
        decision_id = record["decision_receipt_id"]
        reason_code = record["reason_code"]
        decision_prefix = (
            "cursor-presentation-" if isinstance(decision_id, str)
            and decision_id.startswith("cursor-presentation-") else "wake-hold-"
        )
        if record["outcome"] in {"woke", "queued"}:
            _record_ref(decision_id, decision_prefix, "decision_receipt_id", refuse)
            if reason_code is not None:
                refuse("reason_code_invalid", "an accepted wake attempt has no refusal reason")
        else:
            if decision_id is not None:
                _record_ref(decision_id, decision_prefix, "decision_receipt_id", refuse)
            _enum(
                reason_code,
                WAKE_ATTEMPT_REFUSED_REASONS,
                "reason_code",
                refuse,
            )
    elif kind == "codex_wait_consent_receipt":
        ident("node_id")
        _bounded_string(record["workspace"], 1, 4096, "workspace", refuse)
        if _terminal_unsafe(record["workspace"]) or not str(record["workspace"]).startswith("/"):
            refuse("workspace_invalid", "workspace must be an absolute terminal-safe path")
        _sha256(record["workspace_map_digest"], "workspace_map_digest", refuse)
        integer("hook_timeout_seconds", 2, 86400)
        integer("wait_deadline_seconds", 1, 86399)
        if record["wait_deadline_seconds"] >= record["hook_timeout_seconds"]:
            refuse("wait_deadline_invalid", "wait deadline must be below hook timeout")
        _enum(record["state"], {"armed", "disarmed"}, "state", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "prep_clear_receipt":
        ident("node_id")
        ident("envelope_recipient")
        _bounded_string(record["workspace"], 1, 4096, "workspace", refuse)
        if _terminal_unsafe(record["workspace"]) or not str(record["workspace"]).startswith("/"):
            refuse("workspace_invalid", "workspace must be an absolute terminal-safe path")
        _sha256(record["workspace_map_digest"], "workspace_map_digest", refuse)
        _opaque_identifier(record["acting_session_id"], "acting_session_id", refuse)
        if _terminal_unsafe(record["acting_session_id"]):
            refuse("acting_session_id_invalid", "acting session is terminal-unsafe")
        _git_sha(record["pushed_tip"], refuse)
        if not isinstance(record["workspace_dirty"], bool):
            refuse("workspace_dirty_invalid", "workspace dirt must be a boolean observation")
        unpushed = record["unpushed_commit_count"]
        if not isinstance(unpushed, int) or isinstance(unpushed, bool) or unpushed < 0:
            refuse("unpushed_commit_count_invalid", "unpushed commit count must be a non-negative integer")
        complement = record["complement"]
        if complement is not None:
            _bounded_string(complement, 1, 1024, "complement", refuse)
            if _terminal_unsafe(complement) or "\n" in complement:
                refuse("complement_invalid", "the complement must be one terminal-safe line")
        # LC-R4: an incomplete stop must name what it does not cover.
        if (record["workspace_dirty"] or unpushed) and complement is None:
            refuse(
                "prep_clear_complement_missing",
                "a wind-down over a dirty or unpushed workspace must record its complement",
            )
        _record_ref(record["envelope_id"], "msg-", "envelope_id", refuse)
        _record_ref(
            record["released_claim_receipt_id"],
            "codex-wait-session-",
            "released_claim_receipt_id",
            refuse,
        )
        _enum(
            record["wake_release_outcome"],
            {"released", "already_released"},
            "wake_release_outcome",
            refuse,
        )
        release_id = record["wake_release_receipt_id"]
        if record["wake_release_outcome"] == "released":
            _record_ref(release_id, "wake-control-", "wake_release_receipt_id", refuse)
        elif release_id is not None:
            refuse(
                "wake_release_receipt_id_invalid",
                "an already-released claim names no new wake control receipt",
            )
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "codex_wait_session_receipt":
        ident("node_id")
        _bounded_string(record["workspace"], 1, 4096, "workspace", refuse)
        if _terminal_unsafe(record["workspace"]) or not str(record["workspace"]).startswith("/"):
            refuse("workspace_invalid", "workspace must be an absolute terminal-safe path")
        _sha256(record["workspace_map_digest"], "workspace_map_digest", refuse)
        _opaque_identifier(record["acting_session_id"], "acting_session_id", refuse)
        if _terminal_unsafe(record["acting_session_id"]):
            refuse("acting_session_id_invalid", "acting session is terminal-unsafe")
        _enum(record["operation"], {"claim", "arm", "takeover"}, "operation", refuse)
        _enum(record["state"], {"armed"}, "state", refuse)
        predecessor = record["predecessor_receipt_id"]
        if predecessor is not None:
            _record_ref(
                predecessor,
                "codex-wait-session-",
                "predecessor_receipt_id",
                refuse,
            )
        if record["operation"] == "takeover" and predecessor is None:
            refuse("codex_wait_session_predecessor_invalid", "takeover requires its predecessor")
        superseded = record.get("claim_superseded_dead")
        if superseded is not None:
            if not isinstance(superseded, dict) or set(superseded) != {"claimant", "evidence"}:
                refuse("claim_superseded_dead_invalid", "claim supersession evidence is malformed")
            else:
                _opaque_identifier(superseded["claimant"], "claim_superseded_dead.claimant", refuse)
                _enum(superseded["evidence"], {"runtime_missing"}, "claim_superseded_dead.evidence", refuse)
            if record["operation"] != "takeover" or predecessor is None:
                refuse("claim_superseded_dead_invalid", "a supersession receipt needs its dead predecessor")
        if record["operation"] != "takeover" and predecessor is not None:
            refuse("codex_wait_session_predecessor_invalid", "initial arm or claim has no predecessor")
        _record_ref(
            record["consent_receipt_id"],
            "codex-wait-consent-",
            "consent_receipt_id",
            refuse,
        )
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "codex_wait_exhaustion_receipt":
        ident("node_id")
        _sha256(record["session_digest"], "session_digest", refuse)
        integer("waited_seconds", 0, 86399)
        _enum(record["outcome"], {"consent_reopened", "rearmed"}, "outcome", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "wake_waiter_exit_receipt":
        ident("node_id")
        _sha256(record["session_digest"], "session_digest", refuse)
        _enum(record["reason_code"], {"exhausted", "paused", "not_claimant", "consent_withdrawn", "breaker", "integrity_failure", "superseded_session", "observed_item"}, "reason_code", refuse)
        integer("waited_seconds", 0, 86399)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
        if "integrity_failure" in record:
            if record["reason_code"] != "integrity_failure":
                refuse("record_fields_invalid", "integrity diagnostics require an integrity failure exit")
            _wake_exit_integrity_failure(record["integrity_failure"], refuse)


def _validate_wake_control_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind == "confluence_grant":
        _bounded_string(record["consumer"], 1, 64, "consumer", refuse)
        _enum(record["state"], {"granted", "revoked"}, "state", refuse)
        predecessor = record["predecessor_receipt_id"]
        if record["state"] == "granted":
            if predecessor is not None:
                refuse("confluence_grant_predecessor_invalid", "grant has no predecessor receipt")
        else:
            _record_ref(predecessor, "confluence-grant-", "predecessor_receipt_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "wake_control_receipt":
        ident("node_id")
        _sha256(record["session_digest"], "session_digest", refuse)
        _enum(record["operation"], {"pause", "resume"}, "operation", refuse)
        _enum(record["state"], {"paused", "resume_requested"}, "state", refuse)
        if (record["operation"], record["state"]) not in {
            ("pause", "paused"), ("resume", "resume_requested"),
        }:
            refuse("wake_control_state_invalid", "wake control operation and state disagree")
        predecessor = record["predecessor_receipt_id"]
        if record["operation"] == "pause":
            if predecessor is not None:
                refuse("wake_control_predecessor_invalid", "pause has no predecessor receipt")
        else:
            _record_ref(predecessor, "wake-control-", "predecessor_receipt_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if _terminal_unsafe(record["idempotency_key"]):
            refuse("idempotency_key_invalid", "idempotency key is terminal-unsafe")
    elif kind == "wake_daemon_consent_receipt":
        ident("node_id")
        _enum(
            record["harness"],
            {"codex", "cursor", "grok-build", "zcode"}
            if normalized_version == 1
            else {"codex", "cursor"},
            "harness",
            refuse,
        )
        _sha256(record["coordinate_digest"], "coordinate_digest", refuse)
        _bounded_string(record["adapter_version"], 1, 64, "adapter_version", refuse)
        _sha256(record["adapter_digest"], "adapter_digest", refuse)
        integer("min_poll_seconds", 1, 86400)
        integer("max_poll_seconds", 1, 86400)
        integer("max_backoff_seconds", 1, 86400)
        integer("activation_epoch", 1, 2**63 - 1)
        if record["max_poll_seconds"] < record["min_poll_seconds"]:
            refuse("wake_daemon_poll_bounds_invalid", "maximum poll is below minimum")
        if record["max_backoff_seconds"] < record["max_poll_seconds"]:
            refuse("wake_daemon_backoff_bounds_invalid", "maximum backoff is below maximum poll")
        _enum(record["operation"], {"consent", "revoke"}, "operation", refuse)
        _enum(record["state"], {"active", "revoked"}, "state", refuse)
        if (record["operation"], record["state"]) not in {("consent", "active"), ("revoke", "revoked")}:
            refuse("wake_daemon_consent_state_invalid", "consent operation and state disagree")
        predecessor = record["predecessor_receipt_id"]
        if predecessor is not None:
            _record_ref(predecessor, "wake-daemon-consent-", "predecessor_receipt_id", refuse)
        if record["operation"] == "revoke" and predecessor is None:
            refuse("wake_daemon_consent_predecessor_invalid", "revoke requires its active predecessor")
        if record.get("idle_retire_days") is not None:
            days = record["idle_retire_days"]
            if (
                isinstance(days, bool)
                or not isinstance(days, int)
                or not 0 <= days <= 3650
            ):
                refuse(
                    "idle_retire_days_invalid",
                    "idle_retire_days must be an integer 0 through 3650",
                )
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    elif kind == "wake_daemon_lifecycle_receipt":
        ident("node_id")
        _enum(
            record["harness"],
            {"codex", "cursor", "grok-build", "zcode"}
            if normalized_version == 1
            else {"codex", "cursor"},
            "harness",
            refuse,
        )
        _sha256(record["coordinate_digest"], "coordinate_digest", refuse)
        _bounded_string(record["daemon_instance_id"], 1, 64, "daemon_instance_id", refuse)
        integer("activation_epoch", 1, 2**63 - 1)
        _enum(record["event"], {"installed", "started", "stopped", "removed", "revoked", "idle", "paused", "pause_unknown", "wake_attempt", "backpressure", "exhausted", "owner_unknown", "adapter_unknown", "wake_evidence_unknown", "relaunch_required", "refused", "cycle_exception"}, "event", refuse)
        _enum(record["state"], {"inactive", "installed", "running", "stopped", "removed", "revoked", "idle", "paused", "pause_unknown", "backpressure", "exhausted", "unknown", "refused", "relaunch_required"}, "state", refuse)
        reason = record["reason_code"]
        if reason is not None:
            _bounded_string(reason, 1, 128, "reason_code", refuse)
        for exception_field in ("exception_type", "exception_message"):
            exception_value = record.get(exception_field)
            if exception_value is not None:
                _bounded_string(exception_value, 1, 128, exception_field, refuse)
        _sha256(record["adapter_digest"], "adapter_digest", refuse)
        for field in ("plist_digest", "session_digest"):
            if record[field] is not None:
                _sha256(record[field], field, refuse)
        predecessor = record["predecessor_receipt_id"]
        if predecessor is not None:
            _record_ref(predecessor, "wake-daemon-lifecycle-", "predecessor_receipt_id", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    elif kind == "wake_daemon_directory_ownership_record":
        ident("node_id")
        _enum(record["harness"], {"codex", "cursor", "grok-build", "zcode"}, "harness", refuse)
        _sha256(record["coordinate_digest"], "coordinate_digest", refuse)
        _record_ref(record["lifecycle_receipt_id"], "wake-daemon-lifecycle-", "lifecycle_receipt_id", refuse)
        _sha256(record["unit_digest"], "unit_digest", refuse)
        unit_path = record["unit_path"]
        if (
            not isinstance(unit_path, str)
            or "\0" in unit_path
            or not Path(unit_path).is_absolute()
            or str(Path(unit_path)) != unit_path
            or ".." in Path(unit_path).parts
            or unit_path.startswith("//")
        ):
            refuse("unit_path_invalid", "unit path must be a normalized absolute path")
        directories = record["created_directories"]
        if not isinstance(directories, list) or len(directories) > 3:
            refuse("created_directories_invalid", "created directories must be a list of at most three entries")
        paths = set()
        for directory in directories:
            if not isinstance(directory, dict) or set(directory) != {"path", "device", "inode"}:
                refuse("created_directories_invalid", "created directory entries must contain path, device and inode")
            path = directory["path"]
            if (
                not isinstance(path, str)
                or "\0" in path
                or not Path(path).is_absolute()
                or str(Path(path)) != path
                or ".." in Path(path).parts
                or path.startswith("//")
                or path in paths
            ):
                refuse("created_directories_invalid", "created directory paths must be distinct normalized absolute paths")
            paths.add(path)
            for field, minimum in (("device", 0), ("inode", 1)):
                value = directory[field]
                if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
                    refuse("created_directories_invalid", "created directory device and inode must be bounded below integers")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    elif kind == "codex_binding_repair_receipt":
        ident("node_id")
        for field in ("coordinate_digest", "old_executable_digest", "new_executable_digest"):
            _sha256(record[field], field, refuse)
        _record_ref(record["arm_receipt_id"], "codex-wait-session-", "arm_receipt_id", refuse)
        _bounded_string(record["acting_session_id"], 1, 512, "acting_session_id", refuse)
        for field in ("workspace", "declared_executable", "old_executable", "new_executable"):
            value = record[field]
            _bounded_string(value, 1, 4096, field, refuse)
            if (not Path(value).is_absolute() or str(Path(value)) != value
                    or ".." in Path(value).parts or value.startswith("//")):
                refuse(f"{field}_invalid", f"{field} must be a normalized absolute path")
        _bounded_string(record["provider_banner"], 1, 256, "provider_banner", refuse)
        if re.fullmatch(
            r"codex-cli [0-9]+\.[0-9]+\.[0-9]+"
            r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
            r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?",
            record["provider_banner"],
        ) is None:
            refuse("provider_banner_invalid", "provider banner must be one Codex version line")
        _enum(record["reason"], {"recorded_path_vanished"}, "reason", refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)


def _validate_timing_and_presence_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "timing_receipt":
        _bounded_string(record["command"], 1, 64, "command", refuse)
        if "/" in record["command"] or "\\" in record["command"]:
            refuse("command_invalid", "timing command must be a verb path, not a filesystem path")
        _sha256(record["argv_digest"], "argv_digest", refuse)
        if record["node_id"] is not None:
            ident("node_id")
        _timestamp_value(record["started_at"], "started_at", refuse)
        for field in ("wall_seconds", "cpu_seconds"):
            value = record[field]
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(value)
                or value < 0
            ):
                refuse(
                    f"{field}_invalid",
                    f"{field} must be a non-negative finite number of seconds",
                )
        _enum(
            record["outcome"],
            {"ok", "refused", "degraded", "no_result", "error"},
            "outcome",
            refuse,
        )
        code = record["refusal_code"]
        if record["outcome"] in {"ok", "no_result"}:
            if code is not None:
                refuse(
                    "refusal_code_invalid",
                    "ok and no_result timings carry a null refusal_code",
                )
        else:
            _bounded_string(code, 1, 128, "refusal_code", refuse)
    elif kind == "liveness_presence":
        ident("node_id")
        observed = _timestamp_value(record["observed_at"], "observed_at", refuse)
        expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
        if expires <= observed:
            refuse("time_order_invalid", "expires_at must follow observed_at")
        _enum(record["state"], {"present", "silent", "expired"}, "state", refuse)
    elif kind in ("authority_grant", "mutual_exclusion_hold"):
        ident("subject_id" if kind == "authority_grant" else "resource_id"); ident("holder")
        integer("epoch", 1, 2**63 - 1); integer("ttl_seconds", 1, 86400); integer("deadline_seconds", 1, 86400)
        if record["deadline_seconds"] > record["ttl_seconds"]:
            refuse("deadline_exceeds_ttl", "deadline must not exceed TTL")
        first_field = "claimed_at" if kind == "authority_grant" else "acquired_at"
        first = _timestamp_value(record[first_field], first_field, refuse)
        renewed = _timestamp_value(record["renewed_at"], "renewed_at", refuse)
        expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
        released = record["released_at"]
        released_time = None if released is None else _timestamp_value(released, "released_at", refuse)
        if renewed < first or expires < renewed or (released_time is not None and released_time < renewed):
            refuse("time_order_invalid", "interval timestamps move backward")
        state = record["state"]
        _enum(state, {"active", "released", "expired"}, "state", refuse)
        if (state == "released") != (released_time is not None):
            refuse("release_state_invalid", "released_at and state must agree")
    elif kind == "wake_cause":
        ident("node_id")
        _enum(record["cause"], {"self_wake", "external_injection", "resurrection"}, "cause", refuse)
        integer("context_bytes", 0, 65536); integer("wake_count", 1, 1000000)


def _validate_seat_execution_record(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    if kind == "seat_execution":
        if record["schema_version"] != 1:
            refuse("schema_version_invalid", "execution testimony requires schema version one")
        ident("node_id")
        for field in ("acting_session_id", "invocation_id", "source_receipt_id"):
            _bounded_string(record[field], 1, 128, field, refuse)
        for field, prefix in (("work_item_id", "work-"), ("work_claim_id", "transition-")):
            if not isinstance(record[field], str) or re.fullmatch(prefix + _UUID7, record[field]) is None:
                refuse("seat_execution_binding_invalid", "execution needs native work and claim IDs")
        host_source = record["source_kind"] in ("codex_host", "cursor_host", "cursor_tool", "desktop_host")
        _enum(record["source_kind"], {"worker", "cursor", "gateway", "codex_tool",
                                     "codex_host", "cursor_host", "cursor_tool", "desktop_host"}, "source_kind", refuse)
        _sha256(record["source_pin"], "source_pin", refuse)
        binding = record["source_binding"]
        if host_source:
            common = {"contract_pin", "consent_receipt_id", "session_claim_id"}
            if record["source_kind"] == "desktop_host":
                fields = common | {"harness", "hook_event_name", "notification_type",
                    "native_prompt_id", "native_timestamp", "native_event_id", "observed_at"}
            elif record["source_kind"] == "codex_host":
                fields = common | {"hook_event_name", "turn_id", "observed_sequence", "observed_at", "tool_name"}
            elif record["source_kind"] == "cursor_host":
                fields = common | {"cursor_version", "conversation_id", "generation_id", "loop_count", "status"}
            else:
                fields = common | {"cursor_version", "hook_event_name", "conversation_id", "generation_id",
                                   "tool_use_id", "tool_name", "failure_type", "observed_at"}
            if not isinstance(binding, dict) or set(binding) != fields:
                refuse("seat_execution_binding_invalid", "host observation requires its exact closed native binding")
            for field in ("consent_receipt_id", "session_claim_id"):
                _bounded_string(binding[field], 1, 128, field, refuse)
            if record["source_receipt_id"] != binding["session_claim_id"]:
                refuse("seat_execution_binding_invalid", "host source receipt must equal its native session claim")
            if record["source_kind"] == "desktop_host":
                if binding["contract_pin"] != "167b2548837b5ed8163c850355fe125f8c0b6a9c81961188c807740d9e2eb952":
                    refuse("seat_execution_binding_invalid", "desktop notification needs its pinned contract")
                _enum(binding["harness"], {"claude", "grok-build", "opencode"}, "harness", refuse)
                _enum(binding["notification_type"], {"permission_prompt", "idle_prompt"}, "notification_type", refuse)
                expected = "approval_pending" if binding["notification_type"] == "permission_prompt" else "ended"
                if record["event"] != expected:
                    refuse("seat_execution_binding_invalid", "notification type must match its observed outcome")
                _timestamp_value(binding["observed_at"], "observed_at", refuse)
                if binding["harness"] == "opencode":
                    if binding["hook_event_name"] != ("permission.asked" if expected == "approval_pending" else "session.idle") or binding["native_prompt_id"] is not None or binding["native_timestamp"] is not None:
                        refuse("seat_execution_binding_invalid", "OpenCode requires its native plugin event and absent invented prompt/clock")
                    _bounded_string(binding["native_event_id"], 1, 128, "native_event_id", refuse)
                elif binding["native_event_id"] is not None:
                    refuse("seat_execution_binding_invalid", "this native host has no event ID")
                elif binding["harness"] == "claude":
                    if binding["hook_event_name"] != "Notification" or binding["native_timestamp"] is not None or not isinstance(binding["native_prompt_id"], str) or re.fullmatch(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", binding["native_prompt_id"]) is None:
                        refuse("seat_execution_binding_invalid", "Claude notification needs its native prompt UUID and absent timestamp")
                else:
                    if binding["hook_event_name"] != "notification":
                        refuse("seat_execution_binding_invalid", "Grok notification needs its native event name")
                    _bounded_string(binding["native_timestamp"], 1, 128, "native_timestamp", refuse)
                    try:
                        native_stamp = datetime.fromisoformat(binding["native_timestamp"].replace("Z", "+00:00"))
                        if native_stamp.tzinfo is None or native_stamp.utcoffset() is None:
                            raise ValueError("native dispatch timestamp has no offset")
                    except ValueError:
                        refuse("seat_execution_binding_invalid", "Grok dispatch timestamp requires a native date-time with offset")
                    if expected == "approval_pending":
                        _bounded_string(binding["native_prompt_id"], 1, 128, "native_prompt_id", refuse)
                    elif binding["native_prompt_id"] is not None:
                        refuse("seat_execution_binding_invalid", "Grok idle notification has no native prompt identity")
            elif record["source_kind"] == "codex_host":
                _bounded_string(binding["turn_id"], 1, 128, "turn_id", refuse)
                sequence = _json_integer(binding["observed_sequence"])
                if sequence is None or sequence < 1:
                    refuse("seat_execution_binding_invalid", "host observation sequence must be a positive integer")
                _timestamp_value(binding["observed_at"], "observed_at", refuse)
                if binding["hook_event_name"] == "PermissionRequest":
                    if binding["contract_pin"] != "75c73d7a38cfc0e73ef06bd1fc506a44d25874522069ec4fb85e0bf1e7d6b8fb" or record["event"] != "permission_quiet":
                        refuse("seat_execution_binding_invalid", "permission fact requires the pinned PermissionRequest contract")
                    _bounded_string(binding["tool_name"], 1, 128, "tool_name", refuse)
                elif binding["hook_event_name"] == "Interrupt":
                    if binding["contract_pin"] != "be37402db3524543efe1e4058e6b9a3a53f7dd8f7791a9b75bb2accf7842196e" or record["event"] != "interrupted" or binding["tool_name"] is not None:
                        refuse("seat_execution_binding_invalid", "interrupt fact requires its pinned contract and absent tool")
                else:
                    refuse("seat_execution_binding_invalid", "Codex host observation event is unsupported")
            else:
                if binding["contract_pin"] != "044ce0931100af5fe95403e9a692b02932bc3e13a6763f576b851f503fefa518" or binding["cursor_version"] != "3.24.12":
                    refuse("seat_execution_binding_invalid", "Cursor host observation needs the measured native contract and version")
                for field in ("conversation_id", "generation_id"):
                    _bounded_string(binding[field], 1, 128, field, refuse)
                if record["source_kind"] == "cursor_host":
                    loop_count = _json_integer(binding["loop_count"])
                    if loop_count is None or loop_count < 0:
                        refuse("seat_execution_binding_invalid", "Cursor loop count must be a nonnegative integer")
                    _enum(binding["status"], {"completed", "aborted", "error"}, "status", refuse)
                else:
                    if binding["hook_event_name"] != "postToolUseFailure" or binding["failure_type"] != "permission_denied":
                        refuse("seat_execution_binding_invalid", "Cursor denial fact requires native permission_denied testimony")
                    for field in ("tool_use_id", "tool_name"):
                        _bounded_string(binding[field], 1, 128, field, refuse)
                    _timestamp_value(binding["observed_at"], "observed_at", refuse)
        elif record["source_kind"] == "codex_tool":
            if not isinstance(binding, dict) or set(binding) != {
                "contract_pin", "turn_id", "tool_use_id", "tool_name",
                "consent_receipt_id", "session_claim_id"
            }:
                refuse("seat_execution_binding_invalid", "host source needs the exact retained PostToolUse binding")
            if binding["contract_pin"] != "8ea1e4bccb262fad05b85c300d562d2653c5a64118d6a2c5704468fc4ea836a9" or binding["tool_name"] != "Bash":
                refuse("seat_execution_binding_invalid", "host source needs the pinned main-thread Bash contract")
            for field in ("turn_id", "tool_use_id", "consent_receipt_id", "session_claim_id"):
                _bounded_string(binding[field], 1, 128, field, refuse)
            if record["source_receipt_id"] != binding["session_claim_id"]:
                refuse("seat_execution_binding_invalid", "host source receipt must equal its native session claim")
        elif binding != "absent_legacy":
            if record["source_kind"] != "worker" or not isinstance(binding, dict) or set(binding) != {
                "run_id", "attempt_id", "binding_record_id", "attempt_binding"
            }:
                refuse("seat_execution_binding_invalid", "execution source needs an exact native worker join or absent_legacy")
            for field in ("run_id", "attempt_id", "binding_record_id"):
                _opaque_identifier(binding[field], field, refuse)
            _attempt_binding(binding["attempt_binding"], record["acting_session_id"], refuse)
            if not isinstance(binding["attempt_binding"], dict) or binding["attempt_id"] != binding["attempt_binding"]["attempt_id"]:
                refuse("seat_execution_binding_invalid", "source attempt must equal its retained attempt binding")
        _bounded_string(record["workspace"], 1, 4096, "workspace", refuse)
        if not record["workspace"].startswith("/") or str(Path(record["workspace"])) != record["workspace"] or any(part in {".", ".."} for part in record["workspace"].split("/")[1:]):
            refuse("seat_execution_binding_invalid", "execution workspace must be an absolute ordinary coordinate")
        _enum(record["event"], {"running", "ended", "refused_action", "followup_failed", "unknown",
                              "permission_quiet", "interrupted", "tool_request_refused", "approval_pending"}, "event", refuse)
        if record['event'] not in {
            'worker': {'running', 'ended', 'unknown'},
            'cursor': {'running', 'followup_failed', 'unknown'},
            'gateway': {'running', 'refused_action', 'unknown'},
            'codex_tool': {'running', 'refused_action'},
            'codex_host': {'permission_quiet', 'interrupted'},
            'cursor_host': {'ended'},
            'cursor_tool': {'tool_request_refused'},
            'desktop_host': {'approval_pending', 'ended'},
        }[record['source_kind']]:
            refuse('seat_execution_source_invalid', 'execution event is unsupported by its native source')
        if host_source:
            if any(record[field] is not None for field in ("command", "code", "detail")):
                refuse("seat_execution_detail_invalid", "host lifecycle command, refusal code and body must be typed absent")
        else:
            if record["code"] is not None:
                _bounded_string(record["code"], 1, 128, "code", refuse)
            _bounded_string(record["command"], 1, 1024, "command", refuse)
            # Refusal BODY is preserved as data, including line breaks; renderers
            # escape it. Never print this field as terminal control text.
            if not isinstance(record["detail"], str) or len(record["detail"]) > 8192:
                refuse("seat_execution_detail_invalid", "execution detail must be bounded text")
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        if record["envelope_id"] is not None and (not isinstance(record["envelope_id"], str) or re.fullmatch("msg-" + _UUID7, record["envelope_id"]) is None):
            refuse("seat_execution_envelope_invalid", "notice must name a native message ID")
        if not host_source and (record["event"] == "running") != (record["code"] is None):
            refuse("seat_execution_code_invalid", "only running testimony has no cause code")


def _validate_work_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "work_item":
        if record["schema_version"] == 2:
            from .adhoc_workspace import validate_borrowed_binding
            try:
                borrowed = validate_borrowed_binding(record["adhoc_binding"])
            except ProtocolRefusal:
                refuse("adhoc_binding_changed", "version two work requires a closed borrowed binding")
            if record["workspace"] != borrowed["workspace"]:
                refuse("adhoc_binding_changed", "borrowed work and profile workspace must agree")
        if record["schema_version"] == 1 and "car_binding" not in record:
            refuse("car_binding_invalid", "version one work items require a structured car binding")
        _bounded_string(record["title"], 1, 256, "title", refuse)
        ident("owner")
        _artifact_bindings(record["artifact_bindings"], refuse)
        if "car_binding" in record:
            if record["schema_version"] != 1:
                refuse("schema_version_invalid", "structured car items require schema version one")
            car = record["car_binding"]
            if not isinstance(car, dict) or set(car) != {"row", "repository", "branch"}:
                refuse("car_binding_invalid", "car binding must name exactly row, repository and branch")
            for field in ("row", "repository", "branch"):
                _bounded_string(car[field], 1, 256, "car_" + field, refuse)
                if not isinstance(car[field], str) or re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", car[field]) is None or any(part in {".", ".."} for part in car[field].split("/")):
                    refuse("car_binding_invalid", "car coordinates must be lexical, bounded and terminal-safe")
            if not any(binding["repo"] == car["repository"] for binding in record["artifact_bindings"]):
                refuse("car_binding_invalid", "car repository needs a recorded Git artifact binding")
        needs = record.get("needs", [])
        if not isinstance(needs, list) or len(needs) > 64:
            refuse("needs_invalid", "needs must contain at most 64 work ids")
        seen_needs = set()
        for dependency in needs:
            if (
                not isinstance(dependency, str)
                or re.fullmatch("work-" + _UUID7, dependency) is None
                or dependency in seen_needs
            ):
                refuse("needs_invalid", "needs must contain unique work UUIDv7 ids")
            seen_needs.add(dependency)
        if "workspace" in record and record["schema_version"] != 2:
            workspace = record["workspace"]
            if workspace is not None and (
                not _worker_workspace_shape(workspace)
                or workspace.rsplit("/", 1)[-1] != record["id"]
            ):
                refuse(
                    "workspace_invalid",
                    "workspace must be the ruled absolute path derived from the work id",
                )
    elif kind == "intake_snapshot":
        source_kind = record["source_kind"]
        _enum(source_kind, {"local_markdown", "github_issue"}, "source_kind", refuse)
        source_id = record["source_id"]
        if not isinstance(source_id, str) or _INTAKE_SOURCE_ID.fullmatch(source_id) is None:
            refuse("source_id_invalid", "source_id must use the ruled local-file or GitHub issue shape")
        if (
            source_kind == "local_markdown" and not source_id.startswith("file:")
        ) or (
            source_kind == "github_issue" and not source_id.startswith("github:")
        ):
            refuse("source_id_invalid", "source_id prefix must match source_kind")
        if source_id.startswith("file:"):
            relative = source_id[5:]
            if relative.startswith("/") or any(part in {"", ".", ".."} for part in relative.split("/")):
                refuse("source_id_invalid", "local source_id must be a relative path without dot components")
        _timestamp_value(record["retrieved_at_testimony"], "retrieved_at_testimony", refuse)
        _sha256(record["content_digest"], "content_digest", refuse)
        _sha256(record["metadata_digest"], "metadata_digest", refuse)
        if (
            not isinstance(record["payload_path"], str)
            or _INTAKE_PAYLOAD_PATH.fullmatch(record["payload_path"]) is None
            or record["payload_path"] != f"intake/v0/{record['id']}.json"
        ):
            refuse("payload_path_invalid", "payload_path must be the root-relative intake snapshot path")
        _bounded_string(record["title"], 1, 256, "title", refuse)
        _run_item_id(record["work_item_id"], "work_item_id", refuse)
        _sha256(record["idempotency_key"], "idempotency_key", refuse)
    elif kind == "work_notification_record":
        _record_ref(record["work_item_id"], "work-", "work_item_id", refuse)
        ident("dispatcher")
        if record["phase"] not in ("intent", "sent") or record["transition"] not in ("add", "complete"):
            refuse("work_notification_invalid", "notification phase and transition must name the closed journal grammar")
        if record["phase"] == "intent":
            if record["transition"] != "add" or any(record[field] is not None for field in (
                    "recipient", "transition_id", "envelope_id", "idempotency_key")):
                refuse("work_notification_invalid", "only add has an intent and every send coordinate must be null")
        else:
            if any(record[field] is None for field in ("recipient", "envelope_id", "idempotency_key")):
                refuse("work_notification_invalid", "sent notification requires a recipient, envelope and key")
            ident("recipient")
            _record_ref(record["envelope_id"], "msg-", "envelope_id", refuse)
            _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
            if record["transition"] == "add":
                if record["transition_id"] is not None:
                    refuse("work_notification_invalid", "add notification cannot name a completion transition")
            else:
                if record["transition_id"] is None:
                    refuse("work_notification_invalid", "complete notification must name its completion transition")
                _record_ref(record["transition_id"], "transition-", "transition_id", refuse)
    elif kind == "work_transition":
        if not isinstance(record["work_item_id"], str) or re.fullmatch("work-" + _UUID7, record["work_item_id"]) is None:
            refuse("work_item_id_invalid", "work_item_id must use the work UUIDv7 prefix")
        _enum(record["action"], {"claim", "complete"}, "action", refuse)
        ident("actor"); ident("authority_subject")
        integer("authority_epoch", 1, 2**63 - 1)
        _artifact_bindings(record["artifact_bindings"], refuse)
    elif kind in {"dispatch_revision", "dispatch_return", "dispatch_close"}:
        from .dispatch_records import validate_dispatch_record

        validate_dispatch_record(record, refuse)
    elif kind == "work_handoff_record":
        from .bound_record import CLAIMED, OBSERVED, file_path
        from .work_handoff import command_argv

        def fact(value, fields, provenance):
            if (not isinstance(value, dict) or set(value) != fields | {"provenance"}
                    or value["provenance"] != provenance):
                refuse("handoff_fact_invalid", "the handoff fact must carry its matching provenance")
            return value

        receipts = fact(record["work_receipts"], {"claim_id", "completion_id"}, OBSERVED)
        coordinates = record["coordinates"]
        if not isinstance(coordinates, list) or len(coordinates) not in {1, 2}:
            refuse("handoff_coordinates_invalid", "bind the checkout and optionally its artifact files")
        coordinate = fact(coordinates[0], {"kind", "repository", "ref", "commit", "paths"}, OBSERVED)
        if coordinate["kind"] != "ref" or coordinate["ref"] != "HEAD" or coordinate["paths"] != []:
            refuse("handoff_coordinates_invalid", "bind the checkout's HEAD without path filters")
        _record_ref(record["work_item_id"], "work-", "work_item_id", refuse)
        _record_ref(receipts["claim_id"], "transition-", "claim_id", refuse)
        if receipts["completion_id"] is not None:
            _record_ref(receipts["completion_id"], "transition-", "completion_id", refuse)
        if record["supersedes"] is not None:
            _record_ref(record["supersedes"], "work-handoff-", "supersedes", refuse)
        ident("actor")
        _bounded_string(coordinate["repository"], 1, 4096, "repository", refuse)
        if not Path(coordinate["repository"]).is_absolute():
            refuse("repository_invalid", "the handoff repository must be absolute")
        _git_sha(coordinate["commit"], refuse)
        _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
        _sha256(record["request_digest"], "request_digest", refuse)
        for field in ("remaining", "statements"):
            items = record[field]
            if not isinstance(items, list) or len(items) > 16:
                refuse("handoff_text_invalid", "a handoff accepts up to sixteen entries in each author text list")
            texts = [fact(item, {"text"}, CLAIMED)["text"] for item in items]
            _contract_string_list(texts, field, 0, 16, refuse)
            for text in texts:
                _bounded_string(text, 1, 512, field, refuse)
        runs = record["runs"]
        if not isinstance(runs, list) or len(runs) > 8:
            refuse("handoff_runs_invalid", "a handoff records up to eight commands")
        for run in runs:
            fact(run, {"argv", "exit_code", "test_count", "test_count_source"}, OBSERVED)
            command_argv(run["argv"], refuse)
            if type(run["exit_code"]) is not int or not -(2**31) <= run["exit_code"] < 2**31:
                refuse("handoff_exit_code_invalid", "the exit code must be a signed 32-bit integer")
            source = run["test_count_source"]
            _enum(source, {"unittest_result", "unittest_result_unavailable", "not_instrumented"},
                  "test_count_source", refuse)
            count = run["test_count"]
            if source == "unittest_result":
                if type(count) is not int or not 0 <= count < 2**63:
                    refuse("handoff_test_count_invalid", "unittest testimony requires a nonnegative test count")
            elif count is not None:
                refuse("handoff_test_count_invalid", "an unavailable test count must be null")
        if len(coordinates) == 2:
            files = fact(coordinates[1], {"kind", "repository", "files"}, OBSERVED)
            if files["kind"] != "files" or files["repository"] != coordinate["repository"]:
                refuse("handoff_coordinates_invalid", "artifact files must belong to the bound checkout")
            artifacts = files["files"]
            if not isinstance(artifacts, list) or not 1 <= len(artifacts) <= 64:
                refuse("handoff_artifacts_invalid", "a handoff names 1 to 64 artifacts in its files coordinate")
            paths = []
            for artifact in artifacts:
                if not isinstance(artifact, dict) or set(artifact) != {"path", "sha256"}:
                    refuse("handoff_artifact_invalid", "each bound file must carry its path and digest")
                paths.append(file_path(artifact["path"], refuse).as_posix())
                _sha256(artifact["sha256"], "artifact_digest", refuse)
            if paths != sorted(set(paths)):
                refuse("handoff_artifacts_invalid", "bound artifact paths must be sorted and unique")


def _validate_authority_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "capability":
        ident("node_id")
        _capability(record["capability"], refuse)
        _enum(record["mode"], {"unavailable", "read_only", "read_write"}, "capability_mode", refuse)
        _bounded_scope(record["scope"], refuse)
        observed = _timestamp_value(record["observed_at"], "observed_at", refuse)
        expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
        if expires <= observed:
            refuse("time_order_invalid", "capability expiry must follow observation")
    elif kind == "capability_grant":
        ident("worker_id"); ident("authority_subject")
        _capability(record["capability_name"], refuse)
        _sha256(record["policy_digest"], "policy_digest", refuse)
        _record_ref(record["approval_request_id"], "approval-request-", "approval_request_id", refuse)
        _record_ref(record["approval_decision_id"], "approval-decision-", "approval_decision_id", refuse)
        integer("authority_epoch", 1, 2**63 - 1)
        _timestamp_value(record["expires_at"], "expires_at", refuse)
        _sha256(record["grant_digest"], "grant_digest", refuse)
        if record["grant_digest"] != capability_grant_digest(record):
            refuse("capability_grant_digest_invalid", "grant_digest must cover the exact governed grant fields")
    elif kind == "capability_revoked":
        _record_ref(record["grant_id"], "capability-grant-", "grant_id", refuse)
        _enum(record["reason_code"], {"operator_revoked", "authority_revoked", "worker_unregistered", "policy_replaced"}, "reason_code", refuse)
        replacement = record["replacement_policy_digest"]
        if record["reason_code"] == "policy_replaced":
            _sha256(replacement, "replacement_policy_digest", refuse)
        elif replacement is not None:
            refuse("replacement_policy_digest_invalid", "only policy_replaced names a replacement policy digest")
    elif kind == "approval_request":
        ident("requester"); ident("authority_subject")
        _capability(record["capability"], refuse)
        _bounded_scope(record["scope"], refuse)
        integer("requested_ttl_seconds", 1, 86400)
        integer("authority_epoch", 1, 2**63 - 1)
        requested = _timestamp_value(record["requested_at"], "requested_at", refuse)
        expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
        if expires <= requested:
            refuse("time_order_invalid", "approval request expiry must follow request")
        if record["schema_version"] == 1:
            _sha256(record["exact_action_digest"], "exact_action_digest", refuse)
    elif kind == "approval_decision":
        if not isinstance(record["request_id"], str) or re.fullmatch("approval-request-" + _UUID7, record["request_id"]) is None:
            refuse("request_id_invalid", "request_id must use the approval request UUIDv7 prefix")
        ident("decider"); ident("authority_subject")
        integer("authority_epoch", 1, 2**63 - 1)
        _enum(record["decision"], {"approved", "denied"}, "decision", refuse)
        decided = _timestamp_value(record["decided_at"], "decided_at", refuse)
        if record["decision"] == "approved":
            _bounded_scope(record["granted_scope"], refuse, field="granted_scope")
            integer("granted_ttl_seconds", 1, 86400)
            if record["reason_code"] is not None:
                refuse("reason_code_invalid", "approved decisions cannot carry a denial reason")
            expires = _timestamp_value(record["expires_at"], "expires_at", refuse)
            if expires <= decided:
                refuse("time_order_invalid", "approved grant expiry must follow decision")
        else:
            if record["granted_scope"] is not None or record["granted_ttl_seconds"] is not None or record["expires_at"] is not None:
                refuse("denial_grant_invalid", "denied decisions cannot carry grant fields")
            _bounded_string(record["reason_code"], 1, 128, "reason_code", refuse)
        if record["schema_version"] == 1:
            _sha256(record["exact_action_digest"], "exact_action_digest", refuse)


def _validate_worker_and_session_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "worker_receipt":
        if not isinstance(record["session_id"], str) or re.fullmatch("worker-" + _UUID7, record["session_id"]) is None:
            refuse("session_id_invalid", "session_id must use the worker UUIDv7 prefix")
        if not isinstance(record["work_item_id"], str) or re.fullmatch("work-" + _UUID7, record["work_item_id"]) is None:
            refuse("work_item_id_invalid", "work_item_id must use the work UUIDv7 prefix")
        ident("node_id"); ident("authority_subject")
        _capability(record["adapter"], refuse)
        _enum(record["transition"], {"claim", "spawn", "drive", "bind_artifact", "complete", "degrade"}, "transition", refuse)
        integer("authority_epoch", 1, 2**63 - 1)
        outcome = record["outcome_code"]
        if record["transition"] == "degrade":
            _enum(outcome, WORKER_OUTCOME_CODES, "outcome_code", refuse)
        elif outcome is not None:
            refuse("outcome_code_invalid", "successful worker transitions cannot carry an outcome code")
        _artifact_bindings(record["artifact_bindings"], refuse)
    elif kind == "worker_refusal":
        ident("node_id")
        _capability(record["adapter"], refuse)
        work_item_id = record["work_item_id"]
        if work_item_id is not None and (
            not isinstance(work_item_id, str)
            or re.fullmatch("work-" + _UUID7, work_item_id) is None
        ):
            refuse("work_item_id_invalid", "work_item_id must be null or use the work UUIDv7 prefix")
        _enum(record["reason_code"], WORKER_REFUSAL_CODES, "reason_code", refuse)
    elif kind == "session_adoption":
        ident("session_id"); ident("manager_node_id"); ident("lease_subject")
        _enum(record["mode"], {"MANAGED"}, "mode", refuse)
        integer("lease_epoch", 1, 2**63 - 1)
        expires = _timestamp_value(record["lease_expires_at"], "lease_expires_at", refuse)
        if expires <= _timestamp_value(record["timestamp"], "timestamp", refuse):
            refuse("time_order_invalid", "managed lease expiry must follow adoption")
    elif kind == "session_release":
        ident("session_id"); ident("manager_node_id"); ident("lease_subject")
        integer("lease_epoch", 1, 2**63 - 1)
        if not isinstance(record["adoption_id"], str) or re.fullmatch("adoption-" + _UUID7, record["adoption_id"]) is None:
            refuse("adoption_id_invalid", "adoption_id must use the adoption UUIDv7 prefix")


def _validate_bridge_and_gateway_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    if kind == "bridge_consent":
        ident("peer_tenant_id"); ident("actor")
        if record["peer_tenant_id"] == record["tenant_id"]:
            refuse("bridge_same_root", "bridge consent peer must be a different tenant")
        if not isinstance(record["bridge_id"], str) or re.fullmatch("bridge-" + _UUID7, record["bridge_id"]) is None:
            refuse("bridge_id_invalid", "bridge_id must use the bridge UUIDv7 prefix")
        _enum(record["direction"], {"bidirectional"}, "direction", refuse)
        _enum(record["state"], {"granted", "revoked"}, "state", refuse)
        _enum(record["scope"], {"advisory_not_consumption"}, "scope", refuse)
    elif kind == "bridge_record":
        ident("left_tenant_id"); ident("right_tenant_id")
        if record["left_tenant_id"] == record["right_tenant_id"]:
            refuse("bridge_same_root", "bridge record tenants must differ")
        if record["tenant_id"] not in {record["left_tenant_id"], record["right_tenant_id"]}:
            refuse("bridge_tenant_mismatch", "bridge record must be stored by one named tenant")
        if not isinstance(record["bridge_id"], str) or re.fullmatch("bridge-" + _UUID7, record["bridge_id"]) is None:
            refuse("bridge_id_invalid", "bridge_id must use the bridge UUIDv7 prefix")
        for field in ("left_consent_id", "right_consent_id"):
            if not isinstance(record[field], str) or re.fullmatch("bridge-consent-" + _UUID7, record[field]) is None:
                refuse(f"{field}_invalid", f"{field} must use the bridge consent UUIDv7 prefix")
        _enum(record["transport"], {"local_filesystem"}, "transport", refuse)
        _enum(record["scope"], {"advisory_not_consumption"}, "scope", refuse)
        _enum(record["state"], {"active", "revoked"}, "state", refuse)
    elif kind == "bridge_forward":
        ident("source_tenant_id"); ident("destination_tenant_id"); ident("sender"); ident("recipient")
        if record["source_tenant_id"] == record["destination_tenant_id"]:
            refuse("bridge_same_root", "bridge forward tenants must differ")
        if record["tenant_id"] not in {record["source_tenant_id"], record["destination_tenant_id"]}:
            refuse("bridge_tenant_mismatch", "bridge forward must be stored by one named tenant")
        if not isinstance(record["bridge_id"], str) or re.fullmatch("bridge-" + _UUID7, record["bridge_id"]) is None:
            refuse("bridge_id_invalid", "bridge_id must use the bridge UUIDv7 prefix")
        if not isinstance(record["forward_id"], str) or re.fullmatch("forward-" + _UUID7, record["forward_id"]) is None:
            refuse("forward_id_invalid", "forward_id must use the forward UUIDv7 prefix")
        for field in ("source_consent_id", "destination_consent_id"):
            if not isinstance(record[field], str) or re.fullmatch("bridge-consent-" + _UUID7, record[field]) is None:
                refuse(f"{field}_invalid", f"{field} must use the bridge consent UUIDv7 prefix")
        _enum(record["direction"], {"outbound", "inbound"}, "direction", refuse)
        _repository(record["repo"], refuse); _git_sha(record["sha"], refuse)
        _repository_document(record["doc"], refuse); _bounded_note(record["note"], refuse)
        _enum(record["stamp"], {"advisory_not_consumption"}, "stamp", refuse)
    elif kind == "bridge_denial":
        ident("source_tenant_id"); ident("destination_tenant_id")
        if not isinstance(record["bridge_id"], str) or re.fullmatch("bridge-" + _UUID7, record["bridge_id"]) is None:
            refuse("bridge_id_invalid", "bridge_id must use the bridge UUIDv7 prefix")
        _enum(record["direction"], {"left_to_right", "right_to_left", "invalid"}, "direction", refuse)
        _enum(record["reason_code"], {
            "bridge_same_root", "bridge_consent_missing", "bridge_consent_revoked",
            "bridge_consent_mismatch", "bridge_not_active", "bridge_direction_invalid",
            "bridge_sender_inactive", "bridge_recipient_inactive",
            "bridge_transport_forbidden", "bridge_root_unknown",
        }, "reason_code", refuse)
        _enum(record["stamp"], {"advisory_not_consumption"}, "stamp", refuse)
    elif kind in {
        "gateway_session_ingress",
        "gateway_capability_declaration",
        "gateway_approval_forward",
    }:
        integer("gateway_version", 0, 0)
        if not isinstance(record["session_id"], str) or re.fullmatch("session-" + _UUID7, record["session_id"]) is None:
            refuse("session_id_invalid", "gateway session_id must use the session UUIDv7 prefix")
        if kind == "gateway_session_ingress":
            ident("actor")
            workspace = record["workspace"]
            if (
                not isinstance(workspace, str)
                or not 2 <= len(workspace) <= 1024
                or not workspace.startswith("/")
                or any(part in {"", ".", ".."} for part in Path(workspace).parts[1:])
            ):
                refuse("workspace_invalid", "gateway workspace must be an absolute lexical path")
            _enum(record["transport"], {"stdio"}, "transport", refuse)
        elif kind == "gateway_capability_declaration":
            capabilities = record["capabilities"]
            if (
                not isinstance(capabilities, list)
                or not 1 <= len(capabilities) <= 64
                or capabilities != sorted(set(capabilities))
            ):
                refuse("capabilities_invalid", "gateway capabilities must be a sorted nonempty unique list")
            for capability in capabilities:
                _capability(capability, refuse)
        else:
            if not isinstance(record["request_id"], str) or re.fullmatch("approval-request-" + _UUID7, record["request_id"]) is None:
                refuse("request_id_invalid", "gateway request_id must use the approval request UUIDv7 prefix")
            _capability(record["capability"], refuse)
            scope = record["scope"]
            if not isinstance(scope, list) or not 1 <= len(scope) <= 32 or scope != sorted(set(scope)):
                refuse("scope_invalid", "gateway approval scope must be a sorted nonempty unique list")
            for item in scope:
                _repository_document(item, refuse)
            _enum(record["state"], {"forwarded_unresolved"}, "state", refuse)


def _validate_spawn_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    integer = checks.integer
    if kind == "task_contract":
        _run_record_binding(record, refuse)
        _bounded_string(record["objective"], 1, 4096, "objective", refuse)
        _contract_string_list(record["non_goals"], "non_goals", 1, 64, refuse); _avoid_areas(record["areas_to_avoid"], refuse)
        _contract_hashes(record["input_hashes"], "input_hashes", refuse); _contract_strings(record["acceptance_checks"], "acceptance_checks", refuse); _contract_strings(record["constraints"], "constraints", refuse)
        _enum(record["risk_class"], {"low", "medium", "high", "critical"}, "risk_class", refuse); _contract_retry_policy(record["retry_policy"], refuse)
        _contract_string_list(record["dependencies"], "dependencies", 0, 64, refuse); _sha256(record["contract_digest"], "contract_digest", refuse)
        if "repository" in record:
            _decision_repository(record["repository"], refuse)
    elif kind == "run_spawn_admission_enabled":
        _run_id(record["run_id"], refuse)
        _record_ref(record["run_admission_binding_id"], "run-admission-bound-", "run_admission_binding_id", refuse)
        _sha256(record["admission_digest"], "admission_digest", refuse)
        _sha256(record["policy_digest"], "policy_digest", refuse)
        try:
            from .admission import AdmissionPlan

            plan = AdmissionPlan.from_canonical(record["base_plan"])
        except (ProtocolRefusal, TypeError, ValueError):
            refuse("spawn_base_plan_invalid", "base_plan must be a complete canonical AdmissionPlan")
        _sha256(record["base_plan_digest"], "base_plan_digest", refuse)
        if record["base_plan_digest"] != plan.digest:
            refuse("spawn_base_plan_digest_invalid", "base_plan_digest must cover the full base plan")
        _timestamp_value(record["enabled_at_testimony"], "enabled_at_testimony", refuse)
    elif kind == "attempt_spawn_policy_bound":
        _run_id(record["run_id"], refuse)
        _run_item_id(record["parent_item_id"], "parent_item_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _sha256(record["parent_fence_token"], "parent_fence_token", refuse)
        _record_ref(record["parent_capability_set_bound_id"], "capability-set-bound-", "parent_capability_set_bound_id", refuse)
        _capability(record["adapter"], refuse)
        _enum(record["subagents_mode"], {"disabled", "observed_only", "managed"}, "subagents_mode", refuse)
        integer("max_children", 0, 8); integer("max_depth", 0, 16)
        _capability_set(record["child_capability_ceiling"], "child_capability_ceiling", refuse)
        _budget_rows(record["spawn_budget_ceiling"], "spawn_budget_ceiling", refuse)
        _workspace_policies(record["workspace_policies"], "workspace_policies", refuse)
        if record["subagents_mode"] != "managed" and any((record["max_children"], record["max_depth"], record["child_capability_ceiling"], record["spawn_budget_ceiling"], record["workspace_policies"])):
            refuse("spawn_policy_limits_invalid", "only managed mode carries child ceilings")
        _timestamp_value(record["bound_at_testimony"], "bound_at_testimony", refuse)
    elif kind == "plan_amendment":
        if record["schema_version"] == 1:
            _run_id(record["run_id"], refuse)
            _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
            _run_item_id(record["parent_item_id"], "parent_item_id", refuse)
            _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
            _record_ref(record["parent_spawn_policy_id"], "attempt-spawn-policy-bound-", "parent_spawn_policy_id", refuse)
            _sha256(record["previous_plan_digest"], "previous_plan_digest", refuse)
            _sha256(record["previous_admission_digest"], "previous_admission_digest", refuse)
            _sha256(record["policy_digest"], "policy_digest", refuse)
            _spawn_children(record["children"], refuse)
            _spawn_dependency_edges(record["dependency_edges"], refuse)
            _sha256(record["plan_digest"], "plan_digest", refuse)
            _sha256(record["admission_digest"], "admission_digest", refuse)
        else:
            _run_record_binding(record, refuse)
            _record_ref(record["task_contract_id"], "task-contract-", "task_contract_id", refuse); _sha256(record["previous_digest"], "previous_digest", refuse)
            _contract_replacement_fields(record["replacement_fields"], refuse)
            _sha256(record["contract_digest"], "contract_digest", refuse)
    elif kind == "spawn_group_created":
        _run_id(record["run_id"], refuse)
        _run_item_id(record["parent_item_id"], "parent_item_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _sha256(record["parent_fence_token"], "parent_fence_token", refuse)
        _record_ref(record["parent_spawn_policy_id"], "attempt-spawn-policy-bound-", "parent_spawn_policy_id", refuse)
        if not _identifier(record["group_key"]):
            refuse("group_key_invalid", "group_key must be a bounded identifier")
        integer("max_children", 1, 8); integer("max_depth", 1, 16)
        _capability_set(record["child_capability_ceiling"], "child_capability_ceiling", refuse)
        _budget_rows(record["aggregate_budget"], "aggregate_budget", refuse)
        _enum(record["workspace_policy"], {"patch_only", "isolated_worktree"}, "workspace_policy", refuse)
        _timestamp_value(record["deadline"], "deadline", refuse)
        _enum(record["join_mode"], {"all_accepted", "all_terminal", "quorum", "first_accepted"}, "join_mode", refuse)
        required = record["required_count"]
        if record["join_mode"] in {"all_accepted", "all_terminal"}:
            if required is not None:
                refuse("required_count_invalid", "all-member joins require null required_count")
        else:
            if not isinstance(required, int) or isinstance(required, bool) or not 1 <= required <= record["max_children"]:
                refuse("required_count_invalid", "threshold joins require a bounded positive count")
            if record["join_mode"] == "first_accepted" and required != 1:
                refuse("required_count_invalid", "first_accepted requires one")
        _enum(record["on_late_result"], {"quarantine", "operator_decision"}, "on_late_result", refuse)
        _enum(record["on_child_failure"], {"fail_group", "continue_until_join_impossible"}, "on_child_failure", refuse)
        if not isinstance(record["cancel_remaining_after_success"], bool):
            refuse("cancel_remaining_after_success_invalid", "cancellation choice must be boolean")
    elif kind == "spawn_group_aborted":
        _run_id(record["run_id"], refuse)
        _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _sha256(record["parent_fence_token"], "parent_fence_token", refuse)
        _enum(record["reason_code"], {"cancellation", "operator_abandonment"}, "reason_code", refuse)
        if record["reason_code"] == "cancellation":
            _record_ref(record["cancel_scope_resolved_id"], "cancel-scope-resolved-", "cancel_scope_resolved_id", refuse)
            if any(record[field] is not None for field in ("operator_id", "authority_subject", "authority_epoch", "capability_record_id")):
                refuse("spawn_abort_authority_invalid", "cancellation abort requires null operator fields")
        else:
            if record["cancel_scope_resolved_id"] is not None:
                refuse("spawn_abort_authority_invalid", "operator abort cannot bind cancellation")
            for field in ("operator_id", "authority_subject"):
                if not _identifier(record[field]):
                    refuse(f"{field}_invalid", f"{field} must be a bounded identifier")
            integer("authority_epoch", 1, 2**63 - 1)
            _record_ref(record["capability_record_id"], "capability-", "capability_record_id", refuse)
        _timestamp_value(record["aborted_at_testimony"], "aborted_at_testimony", refuse)


def _validate_run_facts(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    if kind == "run_environment_observed":
        _run_id(record["run_id"], refuse)
        _run_item_id(record["item_id"], "item_id", refuse)
        _attempt_id(record["attempt_id"], "attempt_id", refuse)
        _enum(record["adapter"], {"claude", "codex", "pi"}, "adapter", refuse)
        nullable_fields = frozenset({
            "harness_version", "model_observed", "provider_observed",
            "workspace_base_commit", "toolchain_fingerprint",
        })
        for field in ("harness_version", "model_observed", "provider_observed"):
            if record[field] is not None:
                _bounded_string(record[field], 1, 512, field, refuse)
        if record["workspace_base_commit"] is not None and (
            not isinstance(record["workspace_base_commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}", record["workspace_base_commit"]) is None
        ):
            refuse("workspace_base_commit_invalid", "workspace base commit must be lowercase Git SHA or null")
        if record["toolchain_fingerprint"] is not None:
            _sha256(record["toolchain_fingerprint"], "toolchain_fingerprint", refuse)
        unknown = record["unknown_fields"]
        if (
            not isinstance(unknown, list)
            or any(field not in nullable_fields for field in unknown)
            or unknown != sorted(set(unknown))
        ):
            refuse("unknown_fields_invalid", "observation unknown fields must be a sorted nullable subset")
        self_reported = record["self_reported_fields"]
        if (
            not isinstance(self_reported, list)
            or any(field not in nullable_fields for field in self_reported)
            or self_reported != sorted(set(self_reported))
        ):
            refuse("self_reported_fields_invalid", "observation self-reported fields must be a sorted observed subset")
        for field in nullable_fields:
            if (record[field] is None) != (field in unknown):
                refuse("run_environment_unknown_invalid", "each absent observation must be named exactly once")
            if record[field] is not None and field not in self_reported:
                refuse("run_environment_provenance_missing", "each observed value must name its provenance")
    elif kind == "run_manifest_fact":
        _attempt_id(record["attempt_id"], "attempt_id", refuse)
        _run_id(record["run_id"], refuse)
        _run_item_id(record["item_id"], "item_id", refuse)
        _enum(record["adapter"], {"claude", "codex", "pi"}, "adapter", refuse)
        nullable_fields = frozenset({
            "harness_version", "model_observed", "provider_observed",
            "workspace_base_commit", "toolchain_fingerprint",
        })
        for field in ("harness_version", "model_observed", "provider_observed"):
            if record[field] is not None:
                _bounded_string(record[field], 1, 512, field, refuse)
        _record_ref(
            record["capability_set_bound_id"],
            "capability-set-bound-",
            "capability_set_bound_id",
            refuse,
        )
        _record_ref(
            record["task_contract_id"], "task-contract-", "task_contract_id", refuse
        )
        _sha256(record["task_contract_digest"], "task_contract_digest", refuse)
        _sha256(record["policy_digest"], "policy_digest", refuse)
        if record["tool_set"] is not None:
            _capability_set(record["tool_set"], "tool_set", refuse)
        if record["workspace_base_commit"] is not None and (
            not isinstance(record["workspace_base_commit"], str)
            or re.fullmatch(r"[0-9a-f]{40}", record["workspace_base_commit"])
            is None
        ):
            refuse(
                "workspace_base_commit_invalid",
                "workspace_base_commit must be null or a 40-character lowercase Git object id",
            )
        if record["toolchain_fingerprint"] is not None:
            _sha256(
                record["toolchain_fingerprint"],
                "toolchain_fingerprint",
                refuse,
            )
        if record["budget_allocation"] is not None:
            _budget_rows(record["budget_allocation"], "budget_allocation", refuse)

        approvals = record["approvals_consumed"]
        if not isinstance(approvals, list) or len(approvals) > 1024:
            refuse(
                "approvals_consumed_invalid",
                "approvals_consumed must be a bounded sorted record-id set",
            )
        approval_pattern = re.compile(
            r"(?:approval-request|approval-decision|approval-consumed-resume)-" + _UUID7
        )
        if any(
            not isinstance(value, str) or approval_pattern.fullmatch(value) is None
            for value in approvals
        ) or approvals != sorted(set(approvals)):
            refuse(
                "approvals_consumed_invalid",
                "approvals_consumed must be a bounded sorted approval record-id set",
            )

        commands = record["verification_commands"]
        if commands is not None and (
            not isinstance(commands, list) or len(commands) > 256
        ):
            refuse(
                "verification_commands_invalid",
                "verification_commands must be a bounded command testimony list",
            )
        for command in ([] if commands is None else commands):
            if not isinstance(command, dict) or set(command) != {
                "argv", "exit_code", "self_reported"
            }:
                refuse(
                    "verification_commands_invalid",
                    "verification commands require exactly argv, exit_code, and self_reported",
                )
            argv = command["argv"]
            if (
                not isinstance(argv, list)
                or not 1 <= len(argv) <= 128
                or any(
                    not isinstance(argument, str)
                    or not 1 <= len(argument) <= 4096
                    or _terminal_unsafe(argument)
                    for argument in argv
                )
                or not isinstance(command["exit_code"], int)
                or isinstance(command["exit_code"], bool)
                or not -(2**31) <= command["exit_code"] <= 2**31 - 1
                or not isinstance(command["self_reported"], bool)
            ):
                refuse(
                    "verification_commands_invalid",
                    "verification command testimony violates its bounded closed shape",
                )

        interventions = record["operator_interventions"]
        generic_record_pattern = re.compile(
            r"[a-z][a-z0-9-]{0,126}-" + _UUID7
        )
        if (
            interventions is not None and (
                not isinstance(interventions, list)
            or len(interventions) > 1024
            or any(
                not isinstance(value, str)
                or generic_record_pattern.fullmatch(value) is None
                for value in interventions
            )
            or interventions != sorted(set(interventions))
            )
        ):
            refuse(
                "operator_interventions_invalid",
                "operator_interventions must be a bounded sorted record-id set",
            )
        _enum(
            record["terminal_outcome"],
            {"succeeded", "failed", "cancelled", "skipped", "needs_operator", "uncertain"},
            "terminal_outcome",
            refuse,
        )

        nullable_fields = nullable_fields | frozenset({
            "tool_set", "budget_allocation", "verification_commands",
            "operator_interventions",
        })
        unknown = record["unknown_fields"]
        if (
            not isinstance(unknown, list)
            or any(field not in nullable_fields for field in unknown)
            or unknown != sorted(set(unknown))
        ):
            refuse(
                "unknown_fields_invalid",
                "unknown_fields must be a sorted unique subset of nullable manifest fields",
            )
        for field in nullable_fields:
            if record[field] is None and field not in unknown:
                refuse(
                    "run_manifest_unknown_unnamed",
                    f"null {field} must be named in unknown_fields",
                )
            if field in unknown and record[field] is not None:
                refuse(
                    "run_manifest_unknown_contradicted",
                    f"unknown field {field} must be null",
                )

        unknown_sources = record["unknown_sources"]
        if (
            not isinstance(unknown_sources, list)
            or len(unknown_sources) != len(unknown)
            or any(
                not isinstance(source, dict)
                or set(source) != {"field", "reason"}
                or source["field"] not in nullable_fields
                or not isinstance(source["reason"], str)
                or re.fullmatch(r"[a-z][a-z0-9_]{0,126}", source["reason"])
                is None
                for source in unknown_sources
            )
            or [source["field"] for source in unknown_sources] != unknown
        ):
            refuse(
                "run_manifest_unknown_sources_invalid",
                "unknown_sources must name every unknown field once in sorted order",
            )

        self_reported = record["self_reported_fields"]
        reportable = _SPECS["run_manifest_fact"][1] - _COMMON
        if (
            not isinstance(self_reported, list)
            or any(field not in reportable for field in self_reported)
            or self_reported != sorted(set(self_reported))
        ):
            refuse(
                "self_reported_fields_invalid",
                "self_reported_fields must be a sorted unique subset of manifest fields",
            )


def _validate_child_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    integer = checks.integer
    if kind == "child_admitted":
        _run_id(record["run_id"], refuse)
        _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
        _record_ref(record["plan_amendment_id"], "plan-amendment-", "plan_amendment_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _run_item_id(record["child_item_id"], "child_item_id", refuse)
        integer("child_depth", 1, 16)
        _record_ref(record["task_contract_id"], "task-contract-", "task_contract_id", refuse)
        _sha256(record["task_contract_digest"], "task_contract_digest", refuse)
        _sha256(record["admission_digest"], "admission_digest", refuse)
        _capability_set(record["capability_ceiling"], "capability_ceiling", refuse)
        _budget_rows(record["budget_allocation"], "budget_allocation", refuse)
        _enum(record["workspace_policy"], {"patch_only", "isolated_worktree"}, "workspace_policy", refuse)
        if not _worker_workspace_shape(record["workspace"]):
            refuse("workspace_invalid", "child workspace must use the closed reservation path")
        _timestamp_value(record["admitted_at_testimony"], "admitted_at_testimony", refuse)
    elif kind == "child_rejected":
        _run_id(record["run_id"], refuse)
        _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
        _record_ref(record["plan_amendment_id"], "plan-amendment-", "plan_amendment_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _run_item_id(record["child_item_id"], "child_item_id", refuse)
        _enum(record["reason_code"], {"item_limit", "fanout_limit", "depth_limit", "budget_refusal", "capability_refusal", "workspace_refusal", "deadline_expired", "policy_refusal", "admission_binding_refusal"}, "reason_code", refuse)
        _timestamp_value(record["evaluated_at_testimony"], "evaluated_at_testimony", refuse)
    elif kind == "spawn_group_closed":
        _run_id(record["run_id"], refuse)
        _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
        _record_ref(record["plan_amendment_id"], "plan-amendment-", "plan_amendment_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        for field in ("member_item_ids", "accepted_item_ids", "terminal_item_ids", "rejected_item_ids"):
            _run_item_ids(record[field], field, 0, 8, refuse)
        members = set(record["member_item_ids"])
        if any(not set(record[field]) <= members for field in ("accepted_item_ids", "terminal_item_ids", "rejected_item_ids")):
            refuse("spawn_group_close_sets_invalid", "closure subsets must name immutable members")
        _enum(record["join_mode"], {"all_accepted", "all_terminal", "quorum", "first_accepted"}, "join_mode", refuse)
        required = record["required_count"]
        if required is not None and (not isinstance(required, int) or isinstance(required, bool) or not 1 <= required <= 8):
            refuse("required_count_invalid", "required_count must be null or bounded")
        _enum(record["outcome"], {"satisfied", "failed", "cancelled", "deadline", "needs_operator"}, "outcome", refuse)
        _enum(record["close_reason"], {"all_members_accepted", "all_members_terminal", "quorum_reached", "first_accepted", "join_impossible", "deadline_expired", "untracked_descendant_unknown", "member_needs_operator", "child_failure", "parent_cancelled"}, "close_reason", refuse)
        allowed_reasons = {
            "satisfied": {"all_members_accepted", "all_members_terminal", "quorum_reached", "first_accepted"},
            "failed": {"child_failure", "join_impossible"},
            "cancelled": {"parent_cancelled"},
            "deadline": {"deadline_expired"},
            "needs_operator": {"untracked_descendant_unknown", "member_needs_operator"},
        }
        if record["close_reason"] not in allowed_reasons[record["outcome"]]:
            refuse("spawn_group_close_invalid", "close outcome and reason must use the exact matrix")
        cancel_scope = record["cancel_scope_resolved_id"]
        if cancel_scope is not None:
            _record_ref(record["cancel_scope_resolved_id"], "cancel-scope-resolved-", "cancel_scope_resolved_id", refuse)
        if record["outcome"] == "cancelled" and cancel_scope is None:
            refuse("spawn_group_close_invalid", "cancelled close requires resolved parent cancellation")
        if record["outcome"] not in {"cancelled", "satisfied"} and cancel_scope is not None:
            refuse("spawn_group_close_invalid", "only cancelled or satisfied sibling cleanup can bind cancellation")
        _timestamp_value(record["closed_at_testimony"], "closed_at_testimony", refuse)
    elif kind == "untracked_descendant":
        _run_id(record["run_id"], refuse)
        _run_item_id(record["parent_item_id"], "parent_item_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _capability(record["adapter"], refuse)
        _bounded_string(record["provider_descendant_id"], 1, 512, "provider_descendant_id", refuse)
        _enum(record["state"], {"observed", "terminated", "adopted", "unknown"}, "descendant_state", refuse)
        if record["adopted_item_id"] is not None:
            _run_item_id(record["adopted_item_id"], "adopted_item_id", refuse)
        if (record["state"] == "adopted") != (record["adopted_item_id"] is not None):
            refuse("adopted_item_id_invalid", "only adopted descendants name one managed item")
        _enum(record["reason_code"], {"native_descendant_observed", "adapter_terminated", "adopted_managed", "observation_uncertain"}, "reason_code", refuse)
        _timestamp_value(record["observed_at_testimony"], "observed_at_testimony", refuse)
    elif kind == "descendant_observation_closed":
        _run_id(record["run_id"], refuse)
        _run_item_id(record["parent_item_id"], "parent_item_id", refuse)
        _attempt_id(record["parent_attempt_id"], "parent_attempt_id", refuse)
        _sha256(record["parent_fence_token"], "parent_fence_token", refuse)
        _record_ref(record["attempt_spawn_policy_id"], "attempt-spawn-policy-bound-", "attempt_spawn_policy_id", refuse)
        _capability(record["adapter"], refuse)
        if not isinstance(record["observed_descendant_ids"], list) or len(record["observed_descendant_ids"]) > 64:
            refuse("observed_descendant_ids_invalid", "observed descendants must be sorted unique and bounded")
        for item in record["observed_descendant_ids"]:
            _bounded_string(item, 1, 512, "provider_descendant_id", refuse)
        if record["observed_descendant_ids"] != sorted(record["observed_descendant_ids"]) or len(record["observed_descendant_ids"]) != len(set(record["observed_descendant_ids"])):
            refuse("observed_descendant_ids_invalid", "observed descendants must be sorted unique and bounded")
        _timestamp_value(record["closed_at_testimony"], "closed_at_testimony", refuse)
    elif kind == "spawn_late_result_disposition":
        _run_id(record["run_id"], refuse)
        _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
        _run_item_id(record["child_item_id"], "child_item_id", refuse)
        if not isinstance(record["result_record_id"], str) or not any(re.fullmatch(prefix + _UUID7, record["result_record_id"]) for prefix in ("run-result-produced-", "run-result-verified-", "run-result-accepted-")):
            refuse("result_record_id_invalid", "late disposition must name one result record")
        _enum(record["disposition"], {"quarantine", "retain_as_non_join_evidence"}, "disposition", refuse)
        for field in ("operator_id", "authority_subject"):
            if not _identifier(record[field]):
                refuse(f"{field}_invalid", f"{field} must be a bounded identifier")
        integer("authority_epoch", 1, 2**63 - 1)
        _record_ref(record["capability_record_id"], "capability-", "capability_record_id", refuse)
        _timestamp_value(record["decided_at_testimony"], "decided_at_testimony", refuse)


def _validate_thread_and_decision_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    if kind in THREAD_OBSERVATION_KINDS:
        _thread_observation_record(record, refuse)
    elif kind == "decision_record":
        _decision_repository(record["repository"], refuse)
        _record_ref(record["decision_id"], "decision-", "decision_id", refuse)
        if record["id"].removeprefix("decision-record-") == record["decision_id"].removeprefix("decision-"):
            refuse(
                "decision_id_not_independent",
                "decision record and logical decision identities must use independent UUIDv7 components",
            )
        _decision_scope(record["scope"], record["task_contract_id"], refuse)
        _bounded_string(record["statement"], 1, 4096, "statement", refuse)
        _enum(record["status"], {"proposed", "accepted", "rejected"}, "decision_status", refuse)
        _enum(record["author_authority"], _DECISION_AUTHOR_AUTHORITIES, "author_authority", refuse)
        if record["status"] in {"accepted", "rejected"} and record["author_authority"] == "worker":
            refuse("decision_terminal_authority_invalid", "workers may not author terminal decision records")
        _decision_source_artifact_ids(record["source_artifact_ids"], refuse)
        task_contract_id = record["task_contract_id"]
        if task_contract_id is not None:
            _record_ref(task_contract_id, "task-contract-", "task_contract_id", refuse)
        _bounded_string(record["decided_by"], 1, 64, "decided_by", refuse)
        if record["supersedes"] is not None:
            _record_ref(record["supersedes"], "decision-", "supersedes", refuse)
        _decision_digest(record, refuse)


def _validate_run_records(checks: _RecordChecks) -> None:
    record = checks.record
    kind = checks.kind
    refuse = checks.refuse
    ident = checks.ident
    integer = checks.integer
    normalized_version = checks.normalized_version
    if kind in ({"acceptance_receipt", "approval_consumed_for_resume", "attempt_suspended_for_approval", "run_created", "run_admission_bound", "run_policy_bound", "worker_pool_bound", "capability_set_bound", "dispatch_decision", "result_produced", "result_verified", "result_accepted", "run_terminal", "attempt_opened", "attempt_started", "attempt_terminal", "retry_scheduled", "retry_exhausted", "cancel_requested", "cancel_scope_resolved", "cancel_observed", "cancel_signal_sent", "cancel_terminal", "cancel_unconfirmed", "stale_attempt_evidence", "stale_evidence_adopted", "attempt_harness_session_bound", "supervisor_orphaned"} | TASK3_CANCELLATION_KINDS):
        if not isinstance(record["run_id"], str) or re.fullmatch("run-" + _UUID7, record["run_id"]) is None:
            refuse("run_id_invalid", "run_id must use the run UUIDv7 prefix")
        if kind == "attempt_suspended_for_approval":
            _run_item_id(record["item_id"], "item_id", refuse)
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _record_ref(record["attempt_started_id"], "attempt-started-", "attempt_started_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
            _capability(record["adapter"], refuse)
            _record_ref(record["approval_request_id"], "approval-request-", "approval_request_id", refuse)
            _sha256(record["exact_action_digest"], "exact_action_digest", refuse)
            _bounded_scope(record["requested_scope"], refuse, field="requested_scope")
            _resume_binding(
                record["resume_mode"],
                record["provider_session_or_thread_id"],
                refuse,
                adapter=record["adapter"],
            )
            _suspension_workspace(record["workspace"], refuse)
            _artifact_bindings([record["workspace_checkpoint"]], refuse)
            ident("execution_authority_subject"); ident("execution_authority_holder")
            integer("authority_epoch_at_request", 1, 2**63 - 1)
            _timestamp_value(record["approval_expiry"], "approval_expiry", refuse)
        elif kind == "approval_consumed_for_resume":
            _run_item_id(record["item_id"], "item_id", refuse)
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
            _record_ref(record["attempt_suspended_id"], "attempt-suspended-approval-", "attempt_suspended_id", refuse)
            _record_ref(record["approval_request_id"], "approval-request-", "approval_request_id", refuse)
            _record_ref(record["approval_decision_id"], "approval-decision-", "approval_decision_id", refuse)
            _sha256(record["exact_action_digest"], "exact_action_digest", refuse)
            _bounded_scope(record["requested_scope"], refuse, field="requested_scope")
            _resume_binding(
                record["resume_mode"],
                record["provider_session_or_thread_id"],
                refuse,
            )
            _suspension_workspace(record["workspace"], refuse)
            _artifact_bindings([record["workspace_checkpoint"]], refuse)
            ident("resume_authority_subject"); ident("resume_authority_holder")
            integer("resume_authority_epoch", 1, 2**63 - 1)
            _timestamp_value(record["consumed_at_testimony"], "consumed_at_testimony", refuse)
        elif kind == "acceptance_receipt":
            _run_item_id(record["item_id"], "item_id", refuse); _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _sha256(record["contract_digest"], "contract_digest", refuse); _contract_string_list(record["check_ids"], "check_ids", 1, 64, refuse)
            ident("reviewer"); _identifier_set(record["evidence_bindings"], "evidence_bindings", 1, 32, refuse, prefix="worker-receipt-")
            _contract_string_list(record["deviations"], "deviations", 0, 64, refuse); _enum(record["result"], {"accepted", "rejected"}, "receipt_result", refuse)
        elif kind == "run_created":
            _sha256(record["plan_digest"], "plan_digest", refuse)
            if "policy_digest" in record:
                _sha256(record["policy_digest"], "policy_digest", refuse)
            _run_item_ids(record["item_ids"], "item_ids", 1, 128, refuse)
            _dependency_edges(record["dependency_edges"], record["item_ids"], refuse)
        elif kind == "run_admission_bound":
            _sha256(record["plan_digest"], "plan_digest", refuse)
            _sha256(record["policy_digest"], "policy_digest", refuse)
            integer("max_active_attempts", 1, 64)
            workers = record["workers"]
            if not isinstance(workers, list) or not 1 <= len(workers) <= 64:
                refuse("run_admission_workers_invalid", "workers must be one bounded lexical table")
            worker_keys = []
            for worker in workers:
                if not isinstance(worker, dict) or set(worker) != {"node_id", "worker_profile"}:
                    refuse("run_admission_workers_invalid", "worker rows must contain exact fields")
                if not _identifier(worker["node_id"]) or not _identifier(worker["worker_profile"]):
                    refuse("run_admission_workers_invalid", "worker rows must contain bounded identifiers")
                worker_keys.append(worker["node_id"])
            if worker_keys != sorted(worker_keys) or len(set(worker_keys)) != len(worker_keys):
                refuse("run_admission_workers_invalid", "workers must be lexical-sorted and unique by node_id")
            reservations = record["budget_reservations"]
            if not isinstance(reservations, list) or len(reservations) > 64:
                refuse("run_admission_budgets_invalid", "budget reservations must be a bounded lexical table")
            budget_keys = []
            for reservation in reservations:
                if not isinstance(reservation, dict) or set(reservation) != {"budget_id", "amount"}:
                    refuse("run_admission_budgets_invalid", "budget rows must contain exact fields")
                amount = reservation["amount"]
                if (
                    not _identifier(reservation["budget_id"])
                    or not isinstance(amount, int)
                    or isinstance(amount, bool)
                    or not 1 <= amount <= 1_000_000_000
                ):
                    refuse("run_admission_budgets_invalid", "budget rows violate their bounded semantics")
                budget_keys.append(reservation["budget_id"])
            if budget_keys != sorted(budget_keys) or len(set(budget_keys)) != len(budget_keys):
                refuse("run_admission_budgets_invalid", "budget reservations must be lexical-sorted and unique")
            items = record["items"]
            if not isinstance(items, list) or not 1 <= len(items) <= 64:
                refuse("run_admission_items_invalid", "items must be one bounded lexical table")
            item_keys = []
            for item in items:
                if not isinstance(item, dict) or set(item) != {
                    "item_id", "workspace_key", "concurrency_key", "capability_selector"
                }:
                    refuse("run_admission_items_invalid", "item rows must contain exact fields")
                _run_item_id(item["item_id"], "item_id", refuse)
                if any(
                    not _identifier(item[field])
                    for field in ("workspace_key", "concurrency_key", "capability_selector")
                ):
                    refuse("run_admission_items_invalid", "item rows must contain bounded semantic keys")
                item_keys.append(item["item_id"])
            if item_keys != sorted(item_keys) or len(set(item_keys)) != len(item_keys):
                refuse("run_admission_items_invalid", "items must be lexical-sorted and unique by item_id")
            _sha256(record["admission_digest"], "admission_digest", refuse)
            if record["admission_digest"] != run_admission_digest(
                workers, record["max_active_attempts"], reservations, items
            ):
                refuse("run_admission_digest_invalid", "admission_digest must cover all canonical admission tables")
        elif kind == "run_policy_bound":
            _sha256(record["policy_digest"], "policy_digest", refuse)
        elif kind == "worker_pool_bound":
            _identifier_set(record["worker_ids"], "worker_ids", 1, 16, refuse)
        elif kind == "capability_set_bound":
            _run_item_id(record["item_id"], "item_id", refuse)
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
            ident("chosen_worker")
            _sha256(record["policy_digest"], "policy_digest", refuse)
            integer("routing_rank", 0, 2**31 - 1)
            _timestamp_value(record["evaluated_at_testimony"], "evaluated_at_testimony", refuse)
            integer("grant_ledger_high_watermark", 1, 100000)
            _effective_grants(record["effective_grants"], record["grant_ledger_high_watermark"], refuse)
            _sha256(record["capability_digest"], "capability_digest", refuse)
            if record["capability_digest"] != capability_set_digest(record["effective_grants"]):
                refuse("capability_set_digest_invalid", "capability_digest must cover sorted effective grant triples")
        elif kind == "dispatch_decision":
            _run_item_id(record["item_id"], "item_id", refuse)
            if not isinstance(record["attempt_id"], str) or re.fullmatch("attempt-" + _UUID7, record["attempt_id"]) is None:
                refuse("attempt_id_invalid", "attempt_id must use the attempt UUIDv7 prefix")
            _identifier_set(record["eligible_workers"], "eligible_workers", 1, 16, refuse)
            ident("chosen_worker")
            _sha256(record["capability_digest"], "capability_digest", refuse)
            _capability(record["reason_code"], refuse)
            _sha256(record["policy_digest"], "policy_digest", refuse)
            integer("routing_rank", 0, 2**31 - 1); integer("scheduler_epoch", 1, 2**63 - 1)
            if record["schema_version"] == 1:
                _record_ref(record["capability_set_bound_id"], "capability-set-bound-", "capability_set_bound_id", refuse)
                if "adapter" in record:
                    _capability(record["adapter"], refuse)
                    _record_ref(record["attempt_spawn_policy_id"], "attempt-spawn-policy-bound-", "attempt_spawn_policy_id", refuse)
        elif kind in {"result_produced", "result_verified", "result_accepted"}:
            _run_item_id(record["item_id"], "item_id", refuse)
            if not isinstance(record["attempt_id"], str) or re.fullmatch("attempt-" + _UUID7, record["attempt_id"]) is None:
                refuse("attempt_id_invalid", "attempt_id must use the attempt UUIDv7 prefix")
            _identifier_set(record["worker_receipt_ids"], "worker_receipt_ids", 1, 32, refuse, prefix="worker-receipt-")
            reference = "dispatch_decision_id" if kind == "result_produced" else ("result_produced_id" if kind == "result_verified" else "predecessor_result_id")
            if not isinstance(record[reference], str) or re.fullmatch("run-(?:dispatch-decision|result-produced|result-verified)-" + _UUID7, record[reference]) is None:
                refuse(reference + "_invalid", "result reference must be a canonical run record id")
            if kind == "result_accepted":
                _enum(record["acceptance_mode"], {"verified", "accepted_unverified"}, "acceptance_mode", refuse)
                if record["acceptance_mode"] == "verified":
                    _record_ref(record["acceptance_receipt_id"], "acceptance-receipt-", "acceptance_receipt_id", refuse)
                elif record["acceptance_receipt_id"] is not None:
                    refuse("acceptance_receipt_invalid", "accepted_unverified must not name an acceptance receipt")
                if record["schema_version"] == 1:
                    _effect_operation_ids(
                        record["effect_operation_ids"], "effect_operation_ids", refuse
                    )
                    integer("effect_ledger_high_watermark", 1, 2**63 - 1)
                    _sha256(
                        record["effect_evidence_digest"],
                        "effect_evidence_digest", refuse,
                    )
        elif kind == "run_terminal":
            _enum(record["outcome"], {"succeeded", "failed", "cancelled", "skipped", "needs_operator", "uncertain", "partially_succeeded"}, "outcome", refuse)
        elif kind == "cancel_requested":
            _enum(record["scope"], {"run", "item", "exact_items"}, "scope", refuse)
            if record["scope"] == "exact_items":
                if normalized_version != 1 or record["item_id"] is not None:
                    refuse("cancel_scope_invalid", "exact-items cancellation is schema v1 with null item_id")
                _run_item_ids(record["item_ids"], "item_ids", 1, 64, refuse)
                _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
            if record["scope"] == "run":
                if record["item_id"] is not None:
                    refuse("cancel_scope_invalid", "run cancellation must use a null item_id")
            elif record["scope"] == "item":
                _run_item_id(record["item_id"], "item_id", refuse)
            ident("requested_by")
        elif kind == "cancel_scope_resolved":
            _record_ref(record["cancel_request_id"], "cancel-requested-", "cancel_request_id", refuse)
            _enum(record["scope"], {"run", "item", "exact_items"}, "scope", refuse)
            if record["scope"] == "run":
                if record["item_id"] is not None:
                    refuse("cancel_scope_invalid", "run cancellation must use a null item_id")
            elif record["scope"] == "item":
                _run_item_id(record["item_id"], "item_id", refuse)
            elif normalized_version != 1 or record["item_id"] is not None:
                refuse("cancel_scope_invalid", "exact-items resolution is schema v1 with null item_id")
            _run_item_ids(record["item_ids"], "item_ids", 1, 128, refuse)
            _attempt_ids(record["attempt_ids"], "attempt_ids", 0, 128, refuse)
        elif kind == "attempt_cancelled_before_start":
            _run_item_id(record["item_id"], "item_id", refuse)
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
            if record["attempt_opened_id"] is not None:
                _record_ref(record["attempt_opened_id"], "attempt-opened-", "attempt_opened_id", refuse)
            if record["retry_scheduled_id"] is not None:
                _record_ref(record["retry_scheduled_id"], "retry-scheduled-", "retry_scheduled_id", refuse)
            if (record["attempt_opened_id"] is None) == (record["retry_scheduled_id"] is None):
                refuse("cancel_transition_invalid", "pre-start cancellation must consume one opened attempt or scheduled retry")
            _sha256(record["fence_token"], "fence_token", refuse)
            _record_ref(record["cancel_scope_resolved_id"], "cancel-scope-resolved-", "cancel_scope_resolved_id", refuse)
            if record["capability_set_bound_id"] is not None:
                _record_ref(record["capability_set_bound_id"], "capability-set-bound-", "capability_set_bound_id", refuse)
            if record["dispatch_decision_id"] is not None:
                _record_ref(record["dispatch_decision_id"], "run-dispatch-decision-", "dispatch_decision_id", refuse)
            _enum(record["reason_code"], {"cancelled_before_start"}, "reason_code", refuse)
            _timestamp_value(record["cancelled_at_testimony"], "cancelled_at_testimony", refuse)
        elif kind == "spawn_child_cancelled_without_attempt":
            _record_ref(record["spawn_group_id"], "spawn-group-created-", "spawn_group_id", refuse)
            _record_ref(record["plan_amendment_id"], "plan-amendment-", "plan_amendment_id", refuse)
            _run_item_id(record["child_item_id"], "child_item_id", refuse)
            if record["child_admitted_id"] is not None:
                _record_ref(record["child_admitted_id"], "child-admitted-", "child_admitted_id", refuse)
            _record_ref(record["cancel_scope_resolved_id"], "cancel-scope-resolved-", "cancel_scope_resolved_id", refuse)
            _enum(record["reason_code"], {"cancelled_without_attempt"}, "reason_code", refuse)
            _timestamp_value(record["cancelled_at_testimony"], "cancelled_at_testimony", refuse)
        elif kind in {"cancel_observed", "cancel_signal_sent", "cancel_terminal", "cancel_unconfirmed"}:
            _record_ref(record["cancel_scope_resolved_id"], "cancel-scope-resolved-", "cancel_scope_resolved_id", refuse)
            _run_item_id(record["item_id"], "item_id", refuse); _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse); _capability(record["adapter"], refuse)
            _enum(record["cancel_mode"], {"native", "local_process_only", "unavailable"}, "cancel_mode", refuse)
        elif kind == "stale_attempt_evidence":
            _run_item_id(record["item_id"], "item_id", refuse); _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _identifier_set(record["worker_receipt_ids"], "worker_receipt_ids", 1, 32, refuse, prefix="worker-receipt-")
            _sha256(record["presented_fence_token"], "presented_fence_token", refuse)
            _attempt_id(record["current_attempt_id"], "current_attempt_id", refuse)
            _sha256(record["current_fence_token"], "current_fence_token", refuse)
        elif kind == "stale_evidence_adopted":
            _run_item_id(record["item_id"], "item_id", refuse)
            _record_ref(record["stale_evidence_id"], "stale-attempt-evidence-", "stale_evidence_id", refuse)
            _attempt_id(record["current_attempt_id"], "current_attempt_id", refuse)
            _sha256(record["current_fence_token"], "current_fence_token", refuse); ident("operator_id")
            ident("authority_subject"); integer("authority_epoch", 1, 2**63 - 1)
            _record_ref(record["capability_record_id"], "capability-", "capability_record_id", refuse)
        elif kind == "attempt_harness_session_bound":
            _run_item_id(record["item_id"], "item_id", refuse); _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
            _record_ref(record["claim_id"], "claim-", "claim_id", refuse)
            _record_ref(record["lease_id"], "lease-", "lease_id", refuse)
            _record_ref(record["worker_session_id"], "worker-", "worker_session_id", refuse)
            if record["schema_version"] == 1:
                _harness_segments_v1(record["harness_segments"], refuse)
            else:
                _harness_segments(record["harness_segments"], refuse)
        elif kind == "supervisor_orphaned":
            _run_item_id(record["item_id"], "item_id", refuse); _attempt_id(record["attempt_id"], "attempt_id", refuse)
            _record_ref(record["claim_id"], "claim-", "claim_id", refuse)
            _record_ref(record["lease_id"], "lease-", "lease_id", refuse)
            _record_ref(record["worker_session_id"], "worker-", "worker_session_id", refuse)
            ident("supervisor_id")
            _enum(record["orphan_class"], {"owner_loss", "unregister", "lease_abandonment"}, "orphan_class", refuse)
            ident("authority_subject"); integer("authority_epoch", 1, 2**63 - 1)
            _record_ref(record["capability_record_id"], "capability-", "capability_record_id", refuse)
    if kind in {"attempt_opened", "attempt_started", "attempt_terminal", "retry_scheduled", "retry_exhausted"}:
        _run_item_id(record["item_id"], "item_id", refuse)
        if kind == "attempt_opened":
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
            integer("ordinal", 1, 32); integer("max_attempts", 1, 32)
            if record["ordinal"] > record["max_attempts"]:
                refuse("ordinal_invalid", "ordinal must not exceed max_attempts")
            integer("scheduler_epoch", 1, 2**63 - 1); _sha256(record["fence_token"], "fence_token", refuse)
            _backoff(record["backoff"], refuse)
        elif kind == "attempt_started":
            _attempt_id(record["attempt_id"], "attempt_id", refuse); integer("ordinal", 1, 32)
            _record_ref(record["attempt_opened_id"], "attempt-opened-", "attempt_opened_id", refuse)
            _record_ref(record["dispatch_decision_id"], "run-dispatch-decision-", "dispatch_decision_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
        elif kind == "attempt_terminal":
            _attempt_id(record["attempt_id"], "attempt_id", refuse); integer("ordinal", 1, 32)
            _record_ref(record["attempt_started_id"], "attempt-started-", "attempt_started_id", refuse)
            _sha256(record["fence_token"], "fence_token", refuse)
            _enum(record["terminal_state"], {"completed", "failed", "cancelled", "uncertain"}, "terminal_state", refuse)
            policy_class = record["policy_class"]
            if record["terminal_state"] == "completed":
                if policy_class is not None or record["reason_code"] != "completed":
                    refuse("terminal_policy_invalid", "completed terminals require null policy and completed reason")
            else:
                _enum(policy_class, {"transient", "permanent", "operator_required", "policy_refusal", "cancelled", "unknown_effect"}, "policy_class", refuse)
                _capability(record["reason_code"], refuse)
            _enum(record["effect_safety"], {"idempotent", "non_idempotent", "unknown_effect"}, "effect_safety", refuse)
            _enum(record["retry_disposition"], {"none", "scheduled", "exhausted"}, "retry_disposition", refuse)
            disposition = record["retry_disposition"]
            closure = ("retry_record_id", "next_attempt_id", "next_ordinal", "retry_delay_ms", "next_scheduler_epoch", "next_fence_token")
            if disposition == "none":
                if any(record[field] is not None for field in closure):
                    refuse("retry_closure_invalid", "none retry disposition requires null closure fields")
            elif disposition == "scheduled":
                _record_ref(record["retry_record_id"], "retry-scheduled-", "retry_record_id", refuse)
                _attempt_id(record["next_attempt_id"], "next_attempt_id", refuse); integer("next_ordinal", 1, 32)
                integer("retry_delay_ms", 0, 86400000); integer("next_scheduler_epoch", 1, 2**63 - 1)
                _sha256(record["next_fence_token"], "next_fence_token", refuse)
            else:
                _record_ref(record["retry_record_id"], "retry-exhausted-", "retry_record_id", refuse)
                if any(record[field] is not None for field in closure[1:]):
                    refuse("retry_closure_invalid", "exhausted retry disposition requires null next-attempt fields")
        elif kind == "retry_scheduled":
            _attempt_id(record["previous_attempt_id"], "previous_attempt_id", refuse)
            _record_ref(record["attempt_terminal_id"], "attempt-terminal-", "attempt_terminal_id", refuse)
            _attempt_id(record["next_attempt_id"], "next_attempt_id", refuse); integer("next_ordinal", 1, 32)
            integer("delay_ms", 0, 86400000); integer("scheduler_epoch", 1, 2**63 - 1)
            _sha256(record["next_fence_token"], "next_fence_token", refuse)
        else:
            _attempt_id(record["attempt_id"], "attempt_id", refuse); integer("ordinal", 1, 32)
            _record_ref(record["attempt_terminal_id"], "attempt-terminal-", "attempt_terminal_id", refuse)
            integer("max_attempts", 1, 32)
            _enum(record["reason_code"], {"max_attempts"}, "reason_code", refuse)


# The archive contract snapshots this routing table and each validator's code.
_RECORD_PAYLOAD_VALIDATORS: Mapping[str, str] = {
    **dict.fromkeys((
        "credential_lease_consumed",
        "credential_lease_granted",
        "credential_lease_revoked",
        "sequencer_epoch",
    ), _validate_sequencer_and_credential_records.__name__),
    **dict.fromkeys((
        "node_lease",
        "provider_switch_receipt",
        "registry_entry",
        "segment_opened",
        "segment_sealed",
    ), _validate_segment_and_registry_records.__name__),
    **dict.fromkeys((
        "declared_route_receipt",
        "registry_role_record",
        "registry_role_transfer",
        "role_template_write_receipt",
    ), _validate_role_and_route_records.__name__),
    **dict.fromkeys(("lane_teardown_receipt", "lane_workspace_record",), _validate_lane_records.__name__),
    **dict.fromkeys((
        "quota_receipt_record",
        "tide_policy_record",
        "tide_receipt",
        "tide_testimony_record",
    ), _validate_quota_and_tide_records.__name__),
    **dict.fromkeys((
        "delivery_claim",
        "message_envelope",
        "native_dispatch_launcher_record",
        "verification_receipt",
    ), _validate_message_records.__name__),
    **dict.fromkeys((
        "bus_epoch_recovery_receipt",
        "bus_epoch_roll_receipt",
        "epoch_archive_removal",
        "epoch_history_commit",
        "ledger_repair_receipt",
    ), _validate_journal_records.__name__),
    **dict.fromkeys((
        "ack_receipt",
        "consumption_receipt",
        "delivered_unpresented",
        "delivery_receipt",
        "denial_receipt",
        "message_retracted",
    ), _validate_delivery_records.__name__),
    **dict.fromkeys((
        "cursor_presentation_receipt",
        "send_readiness_observation",
        "stop_hold_receipt",
        "wake_hold_receipt",
    ), _validate_hold_and_presentation_records.__name__),
    **dict.fromkeys((
        "epoch_carry_verification",
        "retired_home_disarm_receipt",
        "seat_board_receipt",
        "seat_teardown_epoch_verification",
        "seat_teardown_receipt",
    ), _validate_seat_receipts.__name__),
    **dict.fromkeys((
        "codex_wait_consent_receipt",
        "codex_wait_exhaustion_receipt",
        "codex_wait_session_receipt",
        "prep_clear_receipt",
        "wake_attempt_receipt",
        "wake_waiter_exit_receipt",
    ), _validate_waiter_receipts.__name__),
    **dict.fromkeys((
        "codex_binding_repair_receipt",
        "confluence_grant",
        "wake_control_receipt",
        "wake_daemon_consent_receipt",
        "wake_daemon_directory_ownership_record",
        "wake_daemon_lifecycle_receipt",
    ), _validate_wake_control_records.__name__),
    **dict.fromkeys((
        "authority_grant",
        "liveness_presence",
        "mutual_exclusion_hold",
        "timing_receipt",
        "wake_cause",
    ), _validate_timing_and_presence_records.__name__),
    **dict.fromkeys(("seat_execution",), _validate_seat_execution_record.__name__),
    **dict.fromkeys((
        "dispatch_close",
        "dispatch_return",
        "dispatch_revision",
        "intake_snapshot",
        "work_handoff_record",
        "work_item",
        "work_notification_record",
        "work_transition",
    ), _validate_work_records.__name__),
    **dict.fromkeys((
        "approval_decision",
        "approval_request",
        "capability",
        "capability_grant",
        "capability_revoked",
    ), _validate_authority_records.__name__),
    **dict.fromkeys(("session_adoption", "session_release", "worker_receipt", "worker_refusal",), _validate_worker_and_session_records.__name__),
    **dict.fromkeys((
        "bridge_consent",
        "bridge_denial",
        "bridge_forward",
        "bridge_record",
        "gateway_approval_forward",
        "gateway_capability_declaration",
        "gateway_session_ingress",
    ), _validate_bridge_and_gateway_records.__name__),
    **dict.fromkeys((
        "attempt_spawn_policy_bound",
        "plan_amendment",
        "run_spawn_admission_enabled",
        "spawn_group_aborted",
        "spawn_group_created",
        "task_contract",
    ), _validate_spawn_records.__name__),
    **dict.fromkeys(("run_environment_observed", "run_manifest_fact",), _validate_run_facts.__name__),
    **dict.fromkeys((
        "child_admitted",
        "child_rejected",
        "descendant_observation_closed",
        "spawn_group_closed",
        "spawn_late_result_disposition",
        "untracked_descendant",
    ), _validate_child_records.__name__),
    **dict.fromkeys((
        "decision_record",
        "thread_attachment_detached",
        "thread_attachment_registered",
        "thread_observation_recorded",
    ), _validate_thread_and_decision_records.__name__),
    **dict.fromkeys((
        "acceptance_receipt",
        "approval_consumed_for_resume",
        "attempt_cancelled_before_start",
        "attempt_harness_session_bound",
        "attempt_opened",
        "attempt_started",
        "attempt_suspended_for_approval",
        "attempt_terminal",
        "cancel_observed",
        "cancel_requested",
        "cancel_scope_resolved",
        "cancel_signal_sent",
        "cancel_terminal",
        "cancel_unconfirmed",
        "capability_set_bound",
        "dispatch_decision",
        "result_accepted",
        "result_produced",
        "result_verified",
        "retry_exhausted",
        "retry_scheduled",
        "run_admission_bound",
        "run_created",
        "run_policy_bound",
        "run_terminal",
        "spawn_child_cancelled_without_attempt",
        "stale_attempt_evidence",
        "stale_evidence_adopted",
        "supervisor_orphaned",
        "worker_pool_bound",
    ), _validate_run_records.__name__),
}


def is_known_record_kind(kind: object) -> bool:
    """Return whether this reader ships the exact contract for one kind."""

    return isinstance(kind, str) and kind in _SPECS


def validate_unknown_record(record: Any, expected_tenant: str) -> Dict[str, Any]:
    """Validate only the stable envelope shared with a future record kind."""

    def refuse(code: str, detail: str) -> None:
        raise IntegrityFailure(code, detail)

    if not isinstance(record, dict):
        raise IntegrityFailure("record_not_object", "each durable record must be an object")
    if not _COMMON <= frozenset(record):
        raise IntegrityFailure(
            "record_fields_invalid", "unknown record lacks the stable envelope fields"
        )
    kind = record.get("kind")
    if (
        not isinstance(kind, str)
        or re.fullmatch(r"[a-z][a-z0-9_]{0,127}", kind) is None
    ):
        raise IntegrityFailure("record_kind_invalid", "unknown record kind is invalid")
    version = record.get("schema_version")
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or not 0 <= version <= 2**31 - 1
    ):
        raise IntegrityFailure(
            "schema_version_invalid", "unknown record schema version is invalid"
        )
    if record.get("tenant_id") != expected_tenant:
        raise IntegrityFailure(
            "tenant_mismatch", "record tenant does not match the selected root"
        )
    if not _identifier(record["tenant_id"]):
        raise IntegrityFailure("tenant_invalid", "tenant identifier is invalid")
    record_id = record.get("id")
    if (
        not isinstance(record_id, str)
        or not 1 <= len(record_id) <= 256
        or any(ord(character) < 32 or ord(character) == 127 for character in record_id)
    ):
        raise IntegrityFailure("record_id_invalid", "unknown record id is invalid")
    _timestamp_value(record.get("timestamp"), "timestamp", refuse)
    return dict(record)


def validate_artifact_bindings(value: object) -> list[Dict[str, str]]:
    """Validate an adapter boundary value with the durable binding contract."""

    def refuse(code: str, detail: str, remedy: Any = None) -> None:
        raise ProtocolRefusal(code, detail, remedy=remedy)

    _artifact_bindings(value, refuse)
    return [dict(binding) for binding in value]  # type: ignore[union-attr]


def validate_repository_coordinate(value: object) -> str:
    """Validate an explicit repository ledger coordinate without normalizing it."""

    def refuse(code: str, detail: str) -> None:
        raise ProtocolRefusal(code, detail)

    _decision_repository(value, refuse)
    return value  # type: ignore[return-value]


def decision_record_digest(record: Mapping[str, object]) -> str:
    """Return the ruled full-record digest excluding only its own field."""

    try:
        canonical = dict(record)
        canonical.pop("decision_digest", None)
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "decision_not_ijson",
            "decision cannot form canonical I-JSON",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def thread_observation_digest(record: Mapping[str, object]) -> str:
    """Bind the exact normalized testimony without IDs or local timestamps."""

    fields = (
        "attachment_id",
        "provider",
        "provider_thread_id",
        "provider_status",
        "active_flags",
        "provider_updated_at",
        "attention",
        "observation_outcome",
        "observation_reason",
    )
    try:
        canonical = deepcopy({field: record[field] for field in fields})
        updated = canonical["provider_updated_at"]
        if isinstance(updated, dict):
            normalized = _json_integer(updated.get("value"))
            if normalized is not None:
                updated["value"] = normalized
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (KeyError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "thread_observation_not_ijson",
            "thread observation cannot form canonical I-JSON",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def segment_seal_digest(record: Mapping[str, object]) -> str:
    """Return the digest binding a sealed segment's governed metadata."""

    fields = (
        "tenant_id", "segment_number", "opening_record_id", "last_global_ordinal",
        "record_count", "byte_length", "segment_sha256",
    )
    try:
        canonical = {field: record[field] for field in fields}
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (KeyError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "segment_seal_not_ijson",
            "segment seal cannot form canonical I-JSON",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def capability_grant_digest(record: Mapping[str, object]) -> str:
    """Digest the closed grant authority domain without timestamp testimony or record identity."""

    fields = (
        "tenant_id", "worker_id", "capability_name", "policy_digest",
        "approval_request_id", "approval_decision_id", "authority_subject",
        "authority_epoch", "expires_at",
    )
    try:
        canonical = {field: record[field] for field in fields}
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (KeyError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "capability_grant_not_ijson",
            "capability grant cannot form canonical I-JSON",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def capability_set_digest(effective_grants: object) -> str:
    """Digest canonical sorted ``(name, grant id, physical position)`` triples."""

    try:
        triples = [
            [row["capability_name"], row["grant_id"], row["physical_position"]]
            for row in effective_grants  # type: ignore[union-attr]
        ]
        encoded = json.dumps(
            triples,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (KeyError, TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "capability_set_not_ijson",
            "effective grants cannot form canonical I-JSON triples",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def run_admission_digest(
    workers: object,
    max_active_attempts: object,
    budget_reservations: object,
    items: object,
) -> str:
    """Digest the complete canonical runtime-admission semantic tables."""

    try:
        canonical = {
            "workers": workers,
            "max_active_attempts": max_active_attempts,
            "budget_reservations": budget_reservations,
            "items": items,
        }
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise ProtocolRefusal(
            "run_admission_not_ijson",
            "run admission semantics cannot form canonical I-JSON",
        ) from exc
    return hashlib.sha256(encoded).hexdigest()


def _decision_digest(record: Mapping[str, object], refuse: Any) -> None:
    value = record["decision_digest"]
    _sha256(value, "decision_digest", refuse)
    try:
        expected = decision_record_digest(record)
    except ProtocolRefusal as exc:
        refuse(exc.code, exc.detail)
    if value != expected:
        refuse("decision_digest_invalid", "decision_digest must cover the full record excluding itself")


def _decision_relative_prefix(value: object, field: str, refuse: Any) -> None:
    if (
        type(value) is not str
        or not 1 <= len(value) <= 1024
        or value.startswith("/")
        or "\\" in value
        or _terminal_unsafe(value)
        or unicodedata.normalize("NFC", value) != value
        or any(component in {"", ".", ".."} for component in value.split("/"))
    ):
        refuse(field + "_invalid", field + " must be one normalized repository-relative lexical prefix")


def _decision_scope(scope: object, task_contract_id: object, refuse: Any) -> None:
    if type(scope) is not dict or type(scope.get("kind")) is not str:
        refuse("decision_scope_invalid", "scope must use one closed tagged v0 object")
    kind = scope["kind"]
    if kind == "repository":
        if set(scope) != {"kind"}:
            refuse("decision_scope_invalid", "repository scope must have only its kind")
        return
    if kind == "path_prefix":
        if set(scope) != {"kind", "path_prefix"}:
            refuse("decision_scope_invalid", "path-prefix scope must name one prefix")
        _decision_relative_prefix(scope["path_prefix"], "path_prefix", refuse)
        return
    if kind == "contract":
        if set(scope) != {"kind"}:
            refuse("decision_scope_invalid", "contract scope must have only its kind")
        _record_ref(task_contract_id, "task-contract-", "task_contract_id", refuse)
        return
    refuse("decision_scope_invalid", "scope kind is outside the closed v0 vocabulary")


def _decision_source_artifact_ids(value: object, refuse: Any) -> None:
    if type(value) is not list or not 1 <= len(value) <= 64:
        refuse("source_artifact_ids_invalid", "source artifact ids must be a nonempty bounded list")
    sources = []
    for source in value:
        if type(source) is not str or not 1 <= len(source) <= 2048 or _terminal_unsafe(source):
            refuse("source_artifact_id_invalid", "source artifact id is not a closed durable identity")
        if any(pattern.fullmatch(source) is not None for pattern in _DECISION_SOURCE_PATTERNS):
            sources.append(source)
            continue
        document = _DECISION_DOC_SOURCE.fullmatch(source)
        if document is None:
            refuse("source_artifact_id_invalid", "source artifact id is not in the closed v0 taxonomy")
        _decision_relative_prefix(document.group(1), "source_artifact_id", refuse)
        sources.append(source)
    if len(set(sources)) != len(sources):
        refuse("source_artifact_ids_invalid", "source artifact ids must be unique")


def _identifier(value: object) -> bool:
    return isinstance(value, str) and IDENTIFIER_PATTERN.fullmatch(value) is not None


def _repository(value: object, refuse: Any) -> None:
    if not isinstance(value, str) or not 1 <= len(value) <= 128 or _REPOSITORY.fullmatch(value) is None:
        refuse("repo_invalid", "repo must name one repository or owner/repository")


def _decision_repository(value: object, refuse: Any) -> None:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or "\\" in value
        or _terminal_unsafe(value)
    ):
        refuse("repository_invalid", "repository must be one or two bounded lexical segments")
    segments = value.split("/")
    if not 1 <= len(segments) <= 2 or any(
        segment in {"", ".", ".."}
        or _DECISION_REPOSITORY_SEGMENT.fullmatch(segment) is None
        for segment in segments
    ):
        refuse("repository_invalid", "repository must be one or two bounded lexical segments")


def _git_sha(value: object, refuse: Any) -> None:
    if not isinstance(value, str) or _GIT_SHA.fullmatch(value) is None:
        refuse("sha_invalid", "sha must be a 40- or 64-character lowercase Git object id")


def _inherit_refuse(callback: Any) -> Any:
    """Keep a 3-arg remedy plant while 2-arg refusers still fire.

    SEND-REFUSAL-REMEDY-2 calls refuse(code, detail, remedy). Callers such as
    approvals._action_digest, validate_unknown_record, and sequencer
    _intent_refuse still take two positional arguments; invoking them with
    three raised TypeError instead of the named refusal.
    """

    def inherited(code: str, detail: str, remedy: object | None = None) -> Any:
        if remedy is None:
            return callback(code, detail)
        try:
            return callback(code, detail, remedy)
        except TypeError as exc:
            if "positional" not in str(exc) and "argument" not in str(exc):
                raise
            return callback(code, detail)

    return inherited


def _sha256(value: object, field: str, refuse: Any) -> None:
    refuse = _inherit_refuse(refuse)
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
        refuse(
            f"{field}_invalid",
            f"{field} must be a lowercase SHA-256 digest",
            "pass {0} as a lowercase SHA-256 digest".format(field),
        )


def _run_id(value: object, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch("run-" + _UUID7, value) is None:
        refuse("run_id_invalid", "run_id must use the run UUIDv7 prefix")


def _run_item_id(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch("work-" + _UUID7, value) is None:
        refuse(f"{field}_invalid", f"{field} must use the work UUIDv7 prefix")


def _effect_operation_id(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch("effect-op-" + _UUID7, value) is None:
        refuse(f"{field}_invalid", f"{field} must use the effect operation UUIDv7 prefix")


def _effect_operation_ids(
    value: object, field: str, refuse: Any,
) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 1024:
        refuse(f"{field}_invalid", f"{field} must be a sorted unique operation set")
    for operation_id in value:
        _effect_operation_id(operation_id, field, refuse)
    if value != sorted(set(value)):
        refuse(f"{field}_invalid", f"{field} must be a sorted unique operation set")


def _effect_target(value: object, refuse: Any) -> str:
    if not isinstance(value, dict) or set(value) != {"kind", "coordinate", "identity_digest"}:
        refuse("target_invalid", "target must use the exact non-secret target shape")
    _enum(value["kind"], EFFECT_TARGET_KINDS, "target_kind", refuse)
    _bounded_string(value["coordinate"], 1, 1024, "target_coordinate", refuse)
    _sha256(value["identity_digest"], "target_identity_digest", refuse)
    return value["kind"]


def _effect_confirmation(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, dict) or set(value) != {"kind", "locator", "expected_digest"}:
        refuse(f"{field}_invalid", f"{field} must use the exact non-secret confirmation shape")
    _enum(
        value["kind"],
        {"git_ref_equals", "git_remote_ref_equals", "github_idempotency_marker", "deployment_artifact_equals", "none"},
        f"{field}_kind",
        refuse,
    )
    _bounded_string(value["locator"], 1, 1024, f"{field}_locator", refuse)
    _sha256(value["expected_digest"], f"{field}_expected_digest", refuse)


def _effect_nullable_confirmation(value: object, refuse: Any) -> None:
    if value is not None:
        _effect_confirmation(value, "confirmation", refuse)


def _effect_budget_rows(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 64:
        refuse(f"{field}_invalid", f"{field} must be a bounded budget table")
    keys = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"budget_id", "amount"}:
            refuse(f"{field}_invalid", f"{field} rows must use exact fields")
        amount = _json_integer(row["amount"])
        if not _identifier(row["budget_id"]) or amount is None or not 0 <= amount <= 1_000_000_000:
            refuse(f"{field}_invalid", f"{field} rows violate bounded semantics")
        keys.append(row["budget_id"])
    if keys != sorted(set(keys)):
        refuse(f"{field}_invalid", f"{field} rows must be sorted and unique")


def _normalized_effect_budget_rows(value: list[object]) -> list[object]:
    rows = deepcopy(value)
    for row in rows:
        if isinstance(row, dict):
            amount = _json_integer(row.get("amount"))
            if amount is not None:
                row["amount"] = amount
    return rows


def _effect_nullable_budget_rows(value: object, field: str, refuse: Any) -> None:
    if value is not None:
        _effect_budget_rows(value, field, refuse)


def _effect_binding(record: Mapping[str, object], refuse: Any) -> None:
    _effect_operation_id(record["operation_id"], "operation_id", refuse)
    _run_id(record["run_id"], refuse)
    _run_item_id(record["item_id"], "item_id", refuse)
    _attempt_id(record["attempt_id"], "attempt_id", refuse)
    _record_ref(record["attempt_started_id"], "attempt-started-", "attempt_started_id", refuse)
    _sha256(record["fence_token"], "fence_token", refuse)
    _enum(record["effect_type"], EFFECT_TYPES, "effect_type", refuse)
    target_kind = _effect_target(record["target"], refuse)
    if target_kind != _EFFECT_TARGET_BY_TYPE[record["effect_type"]]:
        refuse("target_kind_invalid", "target kind must match the closed effect type pairing")
    _sha256(record["request_digest"], "request_digest", refuse)
    _bounded_string(record["idempotency_key"], 1, 128, "idempotency_key", refuse)
    _effect_confirmation(record["expected_confirmation"], "expected_confirmation", refuse)
    _enum(record["reconciliation_adapter"], _EFFECT_RECONCILIATION_ADAPTERS, "reconciliation_adapter", refuse)
    _enum(record["risk_class"], {"low", "medium", "high", "critical"}, "risk_class", refuse)
    _effect_budget_rows(record["budget_claim"], "budget_claim", refuse)


def _effect_approval_refs(record: Mapping[str, object], refuse: Any) -> None:
    for field, prefix in (
        ("approval_request_id", "approval-request-"),
        ("approval_decision_id", "approval-decision-"),
        ("approval_consumption_id", "approval-consumed-resume-"),
    ):
        if record[field] is not None:
            _record_ref(record[field], prefix, field, refuse)


def _effect_outcome_refs(record: Mapping[str, object], refuse: Any, *, acknowledgement: bool) -> None:
    _record_ref(record["effect_intent_id"], "effect-intent-", "effect_intent_id", refuse)
    _record_ref(record["effect_dispatched_id"], "effect-dispatched-", "effect_dispatched_id", refuse)
    if acknowledgement and record["effect_acknowledged_id"] is not None:
        _record_ref(record["effect_acknowledged_id"], "effect-acknowledged-", "effect_acknowledged_id", refuse)


def _effect_evidence_ref(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch(
        r"(?:effect-confirmed|effect-failed|effect-unknown|effect-reconciled)-" + _UUID7,
        value,
    ) is None:
        refuse(f"{field}_invalid", f"{field} must use a terminal effect evidence UUIDv7 prefix")


def _capability_set(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 64:
        refuse(f"{field}_invalid", f"{field} must be a sorted unique bounded capability set")
    for item in value:
        _capability(item, refuse)
    if value != sorted(value) or len(value) != len(set(value)):
        refuse(f"{field}_invalid", f"{field} must be a sorted unique bounded capability set")


def _budget_rows(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 64:
        refuse(f"{field}_invalid", f"{field} must be a bounded budget table")
    keys = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"budget_id", "amount"}:
            refuse(f"{field}_invalid", f"{field} rows must use exact fields")
        amount = _json_integer(row["amount"])
        if not _identifier(row["budget_id"]) or amount is None or not 1 <= amount <= 1_000_000_000:
            refuse(f"{field}_invalid", f"{field} rows violate bounded semantics")
        keys.append(row["budget_id"])
    if keys != sorted(set(keys)):
        refuse(f"{field}_invalid", f"{field} rows must be sorted and unique")


def _normalized_budget_rows(value: list[object]) -> list[object]:
    rows = deepcopy(value)
    for row in rows:
        if isinstance(row, dict):
            amount = _json_integer(row.get("amount"))
            if amount is not None:
                row["amount"] = amount
    return rows


def _workspace_policies(value: object, field: str, refuse: Any) -> None:
    allowed = {"patch_only", "isolated_worktree"}
    if not isinstance(value, list) or any(not isinstance(item, str) or item not in allowed for item in value):
        refuse(f"{field}_invalid", f"{field} must be a sorted closed workspace-policy set")
    if value != sorted(value) or len(value) != len(set(value)):
        refuse(f"{field}_invalid", f"{field} must be a sorted closed workspace-policy set")


def _spawn_children(value: object, refuse: Any) -> None:
    expected = {
        "item_id", "task_contract_id", "task_contract", "task_contract_digest",
        "depth", "budget_allocation", "capability_ceiling", "workspace_policy",
        "workspace_key", "concurrency_key", "capability_selector",
        "requires_cancellation", "requires_callback", "retry_class",
        "effect_safety", "merge_gate",
    }
    if not isinstance(value, list) or not 1 <= len(value) <= 8:
        refuse("spawn_children_invalid", "children must be a bounded nonempty list")
    keys = []
    contract_ids = []
    for child in value:
        if not isinstance(child, dict) or set(child) != expected:
            refuse("spawn_children_invalid", "children must use exact fields")
        _run_item_id(child["item_id"], "child_item_id", refuse)
        _record_ref(child["task_contract_id"], "task-contract-", "task_contract_id", refuse)
        contract_ids.append(child["task_contract_id"])
        contract = child["task_contract"]
        if not isinstance(contract, dict) or set(contract) != {
            "objective", "non_goals", "areas_to_avoid", "input_hashes",
            "acceptance_checks", "constraints", "risk_class", "retry_policy", "dependencies",
        }:
            refuse("child_task_contract_invalid", "embedded task contract must use exact governed fields")
        try:
            from .contracts import TaskContract, contract_digest

            typed = TaskContract.create(**contract)
        except (ProtocolRefusal, TypeError, ValueError) as exc:
            if isinstance(exc, ProtocolRefusal):
                raise
            refuse("child_task_contract_invalid", "embedded task contract is invalid")
        _sha256(child["task_contract_digest"], "task_contract_digest", refuse)
        if child["task_contract_digest"] != contract_digest(typed):
            refuse("child_task_contract_digest_invalid", "embedded contract digest must match")
        depth = _json_integer(child["depth"])
        if depth is None or not 1 <= depth <= 16:
            refuse("child_depth_invalid", "child depth must be bounded")
        _budget_rows(child["budget_allocation"], "budget_allocation", refuse)
        _capability_set(child["capability_ceiling"], "capability_ceiling", refuse)
        _enum(child["workspace_policy"], {"patch_only", "isolated_worktree"}, "workspace_policy", refuse)
        for field in ("workspace_key", "concurrency_key", "capability_selector", "retry_class"):
            if not _identifier(child[field]):
                refuse(f"{field}_invalid", f"{field} must be a bounded identifier")
        for field in ("requires_cancellation", "requires_callback"):
            if not isinstance(child[field], bool):
                refuse(f"{field}_invalid", f"{field} must be boolean")
        _enum(child["effect_safety"], {"idempotent", "non_idempotent", "unknown_effect"}, "effect_safety", refuse)
        if child["merge_gate"] is not None and not _identifier(child["merge_gate"]):
            refuse("merge_gate_invalid", "merge_gate must be null or a bounded identifier")
        keys.append(child["item_id"])
    if keys != sorted(set(keys)):
        refuse("spawn_children_invalid", "children must be sorted and unique by item_id")
    if len(contract_ids) != len(set(contract_ids)):
        refuse("spawn_contract_id_duplicate", "spawn child contract IDs must be unique")


def _spawn_dependency_edges(value: object, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 8192:
        refuse("dependency_edges_invalid", "spawn dependency edges must be bounded")
    normalized = []
    for edge in value:
        if not isinstance(edge, dict) or set(edge) != {"source", "target", "requires", "failure_policy"}:
            refuse("dependency_edges_invalid", "spawn edges must use exact fields")
        _run_item_id(edge["source"], "dependency_source", refuse)
        _run_item_id(edge["target"], "dependency_target", refuse)
        _enum(edge["requires"], {"produced", "verified", "accepted"}, "requires", refuse)
        _enum(edge["failure_policy"], {"fail_run", "skip_dependent", "continue"}, "failure_policy", refuse)
        if edge["source"] == edge["target"]:
            refuse("dependency_edges_invalid", "spawn edges cannot self-cycle")
        normalized.append((edge["source"], edge["target"], edge["requires"], edge["failure_policy"]))
    if normalized != sorted(set(normalized)):
        refuse("dependency_edges_invalid", "spawn edges must be sorted and unique")


def _attempt_id(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch("attempt-" + _UUID7, value) is None:
        refuse(f"{field}_invalid", f"{field} must use the attempt UUIDv7 prefix")


def _thread_evidence_object(
    value: object,
    field: str,
    measured_values: FrozenSet[object],
    refuse: Any,
    *,
    measured_class: str,
    unknown_value: object,
) -> object:
    if not isinstance(value, dict) or set(value) != {"value", "evidence_class"}:
        refuse(
            f"{field}_invalid",
            f"{field} must use the exact value and evidence_class object",
        )
    item = value["value"]
    evidence_class = value["evidence_class"]
    if evidence_class == "unknown":
        if item != unknown_value:
            refuse(
                f"{field}_invalid",
                f"unknown {field} evidence must use its exact unknown value",
            )
        return item
    if (
        evidence_class != measured_class
        or not isinstance(item, str)
        or item not in measured_values
    ):
        refuse(
            f"{field}_invalid",
            f"{field} violates its closed evidence vocabulary",
        )
    return item


def _thread_observation_record(record: Mapping[str, object], refuse: Any) -> None:
    kind = record["kind"]
    versioned = record["schema_version"] == 2
    _enum(record["provider"], {"codex_local", "claude_local", "pi_local"} if versioned
        else {"codex_local"}, "provider", refuse)
    if record["provider"] == "codex_local" and (
        not isinstance(record["provider_thread_id"], str)
        or re.fullmatch(_PROVIDER_UUID7, record["provider_thread_id"]) is None
    ):
        refuse(
            "provider_thread_id_invalid",
            "provider_thread_id must be one canonical lowercase hyphenated UUIDv7",
        )
    if record["provider"] != "codex_local":
        session = record["provider_thread_id"]
        if (type(session) is not str or not session or len(session) > 512
            or any(unicodedata.category(c).startswith("C") for c in session)
            or len(session.encode("utf-8")) > 512):
            refuse("provider_thread_id_invalid", "provider session identity exceeds its bounded contract")
    if versioned and kind == "thread_observation_recorded":
        refuse("native_status_unsupported", "ad-hoc identity has no authenticated provider status source")

    if kind == "thread_attachment_registered":
        _enum(record["subject_kind"], {"adhoc_dispatch"} if versioned else {"work_item", "attempt"}, "subject_kind", refuse)
        _run_item_id(record["work_item_id"], "work_item_id", refuse)
        if versioned:
            for field, prefix in (("adhoc_profile_id", "adhoc-profile-"),
                                  ("adhoc_dispatch_id", "adhoc-dispatch-")):
                _record_ref(record[field], prefix, field, refuse)
            native = record["native_receipt_id"]
            if type(native) is not str or re.fullmatch(
                r"(?:adhoc-native-opened-|adhoc-lifecycle-)" + _UUID7, native) is None:
                refuse("native_receipt_id_invalid", "thread attachment requires exact native testimony")
        if record["subject_kind"] == "attempt":
            _run_id(record["run_id"], refuse)
            _attempt_id(record["attempt_id"], "attempt_id", refuse)
        if not _identifier(record["registered_by"]):
            refuse("registered_by_invalid", "registered_by must be a bounded identifier")
        _timestamp_value(
            record["registered_at_testimony"],
            "registered_at_testimony",
            refuse,
        )
        return

    _record_ref(record["attachment_id"], "thread-attachment-", "attachment_id", refuse)
    if kind == "thread_attachment_detached":
        if not _identifier(record["detached_by"]):
            refuse("detached_by_invalid", "detached_by must be a bounded identifier")
        _timestamp_value(
            record["detached_at_testimony"],
            "detached_at_testimony",
            refuse,
        )
        return

    provider_status = _thread_evidence_object(
        record["provider_status"],
        "provider_status",
        frozenset({"not_loaded", "idle", "system_error", "active"}),
        refuse,
        measured_class="measured",
        unknown_value="unknown",
    )
    active_flags = record["active_flags"]
    if not isinstance(active_flags, dict) or set(active_flags) != {
        "value",
        "evidence_class",
    }:
        refuse(
            "active_flags_invalid",
            "active_flags must use the exact value and evidence_class object",
        )
    flags_value = active_flags["value"]
    if active_flags["evidence_class"] == "unknown":
        if flags_value is not None:
            refuse("active_flags_invalid", "unknown active_flags must be null")
    elif active_flags["evidence_class"] == "measured":
        allowed_flags = {"waiting_on_approval", "waiting_on_user_input"}
        if (
            not isinstance(flags_value, list)
            or any(not isinstance(item, str) for item in flags_value)
            or flags_value != sorted(set(flags_value))
            or any(item not in allowed_flags for item in flags_value)
            or provider_status != "active" and flags_value
        ):
            refuse(
                "active_flags_invalid",
                "measured active_flags must be a sorted unique closed flag list",
            )
    else:
        refuse(
            "active_flags_invalid",
            "active_flags evidence must be measured or unknown",
        )

    provider_updated_at = record["provider_updated_at"]
    if not isinstance(provider_updated_at, dict) or set(provider_updated_at) != {
        "value",
        "evidence_class",
    }:
        refuse(
            "provider_updated_at_invalid",
            "provider_updated_at must use the exact value and evidence_class object",
        )
    updated_value = provider_updated_at["value"]
    normalized_updated = _json_integer(updated_value)
    if provider_updated_at["evidence_class"] == "unknown":
        if updated_value is not None:
            refuse(
                "provider_updated_at_invalid",
                "unknown provider_updated_at must be null",
            )
    elif (
        provider_updated_at["evidence_class"] != "measured"
        or normalized_updated is None
        or not 0 <= normalized_updated <= 253402300799
    ):
        refuse(
            "provider_updated_at_invalid",
            "measured provider_updated_at must be a bounded Unix-second integer",
        )

    attention = _thread_evidence_object(
        record["attention"],
        "attention",
        frozenset(
            {
                "none",
                "waiting_on_approval",
                "waiting_on_user_input",
                "multiple",
            }
        ),
        refuse,
        measured_class="derived",
        unknown_value="unknown",
    )
    if flags_value is None:
        expected_attention = "unknown"
    elif len(flags_value) == 0:
        expected_attention = "none"
    elif len(flags_value) == 2:
        expected_attention = "multiple"
    else:
        expected_attention = flags_value[0]
    if attention != expected_attention:
        refuse(
            "attention_invalid",
            "attention must be the exact mechanical derivative of active_flags",
        )
    _enum(
        record["observation_outcome"],
        {"observed", "unknown"},
        "observation_outcome",
        refuse,
    )
    _enum(
        record["observation_reason"],
        {
            "exact_thread_read",
            "codex_executable_absent",
            "provider_unavailable",
            "provider_timeout",
            "thread_missing",
            "protocol_invalid",
            "cleanup_failed",
        },
        "observation_reason",
        refuse,
    )
    if record["observation_outcome"] == "observed":
        if (
            record["observation_reason"] != "exact_thread_read"
            or record["provider_status"]["evidence_class"] != "measured"
            or active_flags["evidence_class"] != "measured"
            or provider_updated_at["evidence_class"] != "measured"
            or record["attention"]["evidence_class"] != "derived"
            or provider_status == "unknown"
            or attention == "unknown"
        ):
            refuse(
                "observation_evidence_invalid",
                "observed testimony requires exact measured and derived evidence",
            )
    elif (
        record["observation_reason"] == "exact_thread_read"
        or record["provider_status"] != {
            "value": "unknown",
            "evidence_class": "unknown",
        }
        or active_flags != {"value": None, "evidence_class": "unknown"}
        or provider_updated_at != {"value": None, "evidence_class": "unknown"}
        or record["attention"] != {
            "value": "unknown",
            "evidence_class": "unknown",
        }
    ):
        refuse(
            "observation_evidence_invalid",
            "unknown testimony must preserve unknown evidence for every field",
        )
    _sha256(record["observation_digest"], "observation_digest", refuse)
    if record["observation_digest"] != thread_observation_digest(record):
        refuse(
            "observation_digest_invalid",
            "observation_digest must bind the exact normalized testimony",
        )
    _timestamp_value(
        record["observed_at_testimony"],
        "observed_at_testimony",
        refuse,
    )


def _wake_exit_integrity_failure(value: object, refuse: Any) -> None:
    """Retain structural check identity without retaining exception/message content."""

    def invalid() -> None:
        refuse("record_fields_invalid", "waiter integrity diagnostics violate their closed contract")

    required = {"check_id", "exception_class", "input_identity", "occurrence_count"}
    if not isinstance(value, dict) or not required <= set(value) <= required | {"hold_window_seconds"}:
        invalid()
    if "hold_window_seconds" in value:
        window = value["hold_window_seconds"]
        if not isinstance(window, int) or isinstance(window, bool) or not 0 <= window <= 86399:
            invalid()
    for field, pattern in (
        ("check_id", r"[a-z][a-z0-9_.:-]{0,127}"),
        ("exception_class", r"[A-Za-z_][A-Za-z0-9_.]{0,127}"),
    ):
        if not isinstance(value[field], str) or re.fullmatch(pattern, value[field]) is None:
            invalid()
    count = value["occurrence_count"]
    if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 100000:
        invalid()
    identity = value["input_identity"]
    if (
        not isinstance(identity, dict)
        or not set(identity) <= {"path", "byte_offset", "envelope_id", "operation"}
        or not set(identity) & {"path", "operation"}
    ):
        invalid()
    if "path" in identity:
        path = identity["path"]
        if (
            not isinstance(path, str)
            or not 1 <= len(path) <= 512
            or re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path) is None
            or any(part in {".", ".."} for part in path.split("/"))
        ):
            invalid()
    if "byte_offset" in identity:
        offset = identity["byte_offset"]
        if (
            "path" not in identity
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or not 0 <= offset <= 2**63 - 1
        ):
            invalid()
    if "operation" in identity:
        operation = identity["operation"]
        if not isinstance(operation, str) or re.fullmatch(r"[a-z][a-z0-9_.:-]{0,127}", operation) is None:
            invalid()
    if "envelope_id" in identity:
        envelope_id = identity["envelope_id"]
        if not isinstance(envelope_id, str) or re.fullmatch("msg-" + _UUID7, envelope_id) is None:
            invalid()


def _denial_detail(value: object, reason_code: str, refuse: Any) -> None:
    """Allow additive reply repair advice without widening the denial vocabulary."""

    def invalid() -> None:
        refuse("record_fields_invalid", "denial detail violates its closed reply-refusal contract")

    if not isinstance(value, dict) or set(value) != {
        "case", "requested_reply_to", "remedy"
    }:
        invalid()
    if not isinstance(value["case"], str) or (value["case"], reason_code) not in {
        ("own_outgoing", "reply_to_parties_mismatch"),
        ("other_parties", "reply_to_parties_mismatch"),
        ("unknown_reply", "reply_to_unknown"),
    }:
        invalid()
    reply = value["requested_reply_to"]
    if not isinstance(reply, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", reply) is None:
        invalid()
    remedy = value["remedy"]
    if not isinstance(remedy, str) or re.fullmatch(r"[ -~]{1,1024}", remedy) is None:
        invalid()


def _opaque_identifier(value: object, field: str, refuse: Any) -> None:
    """Accept a bounded opaque binding without imposing a new identifier grammar."""

    _bounded_string(value, 1, 512, field, refuse)


def _resume_binding(
    resume_mode: object,
    provider_id: object,
    refuse: Any,
    *,
    adapter: object = None,
) -> None:
    _enum(resume_mode, {"native", "checkpoint_restart", "unsupported"}, "resume_mode", refuse)
    if provider_id is not None:
        refuse(
            "provider_session_or_thread_id_invalid",
            "current resume modes require a null provider session or thread id",
        )
    if adapter is None:
        if resume_mode == "native":
            refuse("resume_mode_invalid", "native resume remains reserved")
        return
    expected_mode = "checkpoint_restart" if adapter == "codex" else "unsupported"
    if resume_mode != expected_mode:
        refuse(
            "resume_mode_invalid",
            "resume mode must match the current closed adapter matrix",
        )


def _suspension_workspace(value: object, refuse: Any) -> None:
    if not _worker_workspace_shape(value):
        refuse(
            "workspace_invalid",
            "workspace must use the closed orchestrator reservation path",
        )


def _attempt_binding(value: object, worker_session_id: object, refuse: Any) -> None:
    """Validate the reviewer's exact legacy literal or complete opaque binding object."""

    if value == "absent_legacy":
        return
    expected = {"attempt_id", "claim_id", "lease_id", "worker_session_id"}
    if not isinstance(value, dict) or set(value) != expected:
        refuse(
            "attempt_binding_invalid",
            "attempt binding must be absent_legacy or the exact complete binding object",
        )
    for field in sorted(expected):
        _opaque_identifier(value[field], field, refuse)
    if worker_session_id != value["worker_session_id"]:
        refuse(
            "attempt_binding_session_mismatch",
            "attempt binding worker session must equal the envelope worker session",
        )


def _attempt_ids(value: object, field: str, minimum: int, maximum: int, refuse: Any) -> None:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum or value != sorted(set(value)):
        refuse(f"{field}_invalid", f"{field} must be a sorted unique bounded attempt id list")
    for item in value:
        _attempt_id(item, field, refuse)


def _effective_grants(value: object, high_watermark: object, refuse: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        refuse("effective_grants_invalid", "effective_grants must be a nonempty bounded list")
    ordering = []
    for row in value:
        if not isinstance(row, dict) or set(row) != {"capability_name", "grant_id", "physical_position"}:
            refuse("effective_grants_invalid", "each effective grant must use the exact v1 triple object")
        _capability(row["capability_name"], refuse)
        _record_ref(row["grant_id"], "capability-grant-", "grant_id", refuse)
        position = row["physical_position"]
        if not isinstance(position, int) or isinstance(position, bool) or not 1 <= position <= high_watermark:
            refuse("grant_position_invalid", "grant physical position must be within the captured high-watermark")
        ordering.append((row["capability_name"], row["grant_id"], position))
    if ordering != sorted(ordering) or len(set(ordering)) != len(ordering):
        refuse("effective_grants_order_invalid", "effective grant triples must be sorted and unique")


def _harness_segments(value: object, refuse: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        refuse("harness_segments_invalid", "harness segments must be a nonempty bounded list")
    expected = list(range(1, len(value) + 1))
    for ordinal, segment in enumerate(value, 1):
        if not isinstance(segment, dict) or set(segment) != {"ordinal", "harness_session_id"} or segment["ordinal"] != ordinal:
            refuse("harness_segments_invalid", "harness segments must use contiguous explicit ordinals")
        _record_ref(segment["harness_session_id"], "worker-", "harness_session_id", refuse)


def _harness_segments_v1(value: object, refuse: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 32:
        refuse("harness_segments_invalid", "harness segments must be a nonempty bounded list")
    segment_ids = set()
    for ordinal, segment in enumerate(value, 1):
        if (
            not isinstance(segment, dict)
            or not {"ordinal", "harness_session_id", "segment_id", "segment_kind"} <= set(segment)
            or set(segment) - {"ordinal", "harness_session_id", "segment_id", "segment_kind", "predecessor_segment_id"}
            or type(segment.get("ordinal")) is not int
            or segment["ordinal"] != ordinal
        ):
            refuse("harness_segments_invalid", "harness segments must use contiguous explicit ordinals")
        _record_ref(segment["harness_session_id"], "worker-", "harness_session_id", refuse)
        _record_ref(segment["segment_id"], "seg-", "segment_id", refuse)
        if segment["segment_id"] in segment_ids:
            refuse("harness_segment_id_duplicate", "segment_id must be unique within one attempt lineage")
        segment_ids.add(segment["segment_id"])
        _enum(segment["segment_kind"], {"initial", "resume", "fork", "handoff"}, "segment_kind", refuse)
        if segment["segment_kind"] == "initial":
            if "predecessor_segment_id" in segment:
                refuse("harness_segments_invalid", "initial harness segments must omit predecessor_segment_id")
        else:
            if "predecessor_segment_id" not in segment:
                refuse("harness_segments_invalid", "transition harness segments require predecessor_segment_id")
            _record_ref(segment["predecessor_segment_id"], "seg-", "predecessor_segment_id", refuse)



def _validate_lane_workspace_record(record: Dict[str, Any], *, integrity: bool) -> None:
    def invalid(detail: str) -> None:
        if integrity:
            raise IntegrityFailure("lane_workspace_record_invalid", detail)
        raise ProtocolRefusal(
            "lane_workspace_record_invalid", detail,
            "Preserve the lane ledger and repair the named record through governed ledger repair; never infer workspace ownership from an invalid record.",
        )

    for field in ("node_id", "repo"):
        if not _identifier(record[field]):
            invalid(field + " must be a declared identifier")
    row = record["row"]
    if not isinstance(row, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", row) is None:
        invalid("row must be a bounded path-safe identifier")
    if record["path"] != f'{record["node_id"]}/work/{row}':
        invalid("path must be the node work row relative to the declared lanes root")
    if record["branch"] != f'codex/lane/{record["node_id"]}/{row}':
        invalid("branch must name this node and row")
    if not isinstance(record["base_sha"], str) or re.fullmatch(r"[0-9a-f]{40}", record["base_sha"]) is None:
        invalid("base_sha must be the exact local commit observation")
    opened = record["opened_at"]
    if not isinstance(opened, str) or _TIMESTAMP.fullmatch(opened) is None:
        invalid("opened_at must be a UTC RFC3339 timestamp")
    try:
        opened_at = datetime.fromisoformat(opened.replace("Z", "+00:00"))
    except ValueError:
        invalid("opened_at is not a real timestamp")
    if record["state"] == "open":
        if any(record[field] is not None for field in ("closed_at", "closed_by", "opened_record_id", "why")):
            invalid("open records cannot carry close testimony")
    elif record["state"] == "closed":
        predecessor = record["opened_record_id"]
        if not isinstance(predecessor, str) or re.fullmatch(r"lane-workspace-" + _UUID7, predecessor) is None or predecessor == record["id"]:
            invalid("closed record must name a distinct opening record")
        if record["closed_by"] not in ("operation:sweep", "operation:retire") and not _identifier(record["closed_by"]):
            invalid("closed_by must name the explicit closing actor or automatic operation")
        closed = record["closed_at"]
        if not isinstance(closed, str) or _TIMESTAMP.fullmatch(closed) is None:
            invalid("closed_at must be a UTC RFC3339 timestamp")
        try:
            closed_at = datetime.fromisoformat(closed.replace("Z", "+00:00"))
        except ValueError:
            invalid("closed_at is not a real timestamp")
        if closed_at < opened_at:
            invalid("closed_at cannot precede opening")
        why = record["why"]
        if why is not None and (not isinstance(why, str) or not 1 <= len(why.strip()) <= 1024 or _terminal_unsafe(why)):
            invalid("why must be bounded printable force testimony")
    else:
        invalid("state must be open or closed")

def _record_ref(value: object, prefix: str, field: str, refuse: Any) -> None:
    if not isinstance(value, str) or re.fullmatch(re.escape(prefix) + _UUID7, value) is None:
        refuse(
            f"{field}_invalid",
            f"{field} must use the governed record UUIDv7 prefix",
            "pass {0} as an id with the prefix named in detail".format(field),
        )


def _backoff(value: object, refuse: Any) -> None:
    if not isinstance(value, dict) or set(value) != {"strategy", "base_delay_ms", "cap_delay_ms", "jitter"}:
        refuse("backoff_invalid", "backoff must use the exact v0 object")
    _enum(value["strategy"], {"fixed", "exponential"}, "backoff_strategy", refuse)
    for field in ("base_delay_ms", "cap_delay_ms"):
        delay = value[field]
        if not isinstance(delay, int) or isinstance(delay, bool) or not 0 <= delay <= 86400000:
            refuse("backoff_invalid", "backoff delays must be bounded integers")
    if value["base_delay_ms"] > value["cap_delay_ms"]:
        refuse("backoff_invalid", "backoff base delay must not exceed its cap")
    _enum(value["jitter"], {"sha256_25pct"}, "backoff_jitter", refuse)


def _run_item_ids(value: object, field: str, minimum: int, maximum: int, refuse: Any) -> None:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        refuse(f"{field}_invalid", f"{field} must be a sorted unique work-id set")
    seen = set()
    for item in value:
        _run_item_id(item, field, refuse)
        if item in seen:
            refuse(f"{field}_invalid", f"{field} must be a sorted unique work-id set")
        seen.add(item)
    if value != sorted(value):
        refuse(f"{field}_invalid", f"{field} must be a sorted unique work-id set")


def _identifier_set(value: object, field: str, minimum: int, maximum: int, refuse: Any, prefix: str = "") -> None:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        refuse(f"{field}_invalid", f"{field} must be a sorted unique identifier set")
    seen = set()
    for item in value:
        if prefix:
            if not isinstance(item, str) or re.fullmatch(prefix + _UUID7, item) is None:
                refuse(f"{field}_invalid", f"{field} has an invalid prefixed id")
        elif not _identifier(item):
            refuse(f"{field}_invalid", f"{field} has an invalid identifier")
        if item in seen:
            refuse(f"{field}_invalid", f"{field} must be a sorted unique identifier set")
        seen.add(item)
    if value != sorted(value):
        refuse(f"{field}_invalid", f"{field} must be a sorted unique identifier set")


def _contract_string_list(value: object, field: str, minimum: int, maximum: int, refuse: Any) -> None:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        refuse(field + "_invalid", field + " must be a bounded unique list")
    seen = set()
    for item in value:
        _bounded_string(item, 1, 4096, field, refuse)
        if item in seen:
            refuse(field + "_invalid", field + " must be a bounded unique list")
        seen.add(item)


def _contract_hashes(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, dict) or not 1 <= len(value) <= 64:
        refuse(field + "_invalid", field + " must be a bounded nonempty object")
    for key, digest in value.items():
        _bounded_string(key, 1, 128, field, refuse); _sha256(digest, field, refuse)


def _contract_strings(value: object, field: str, refuse: Any) -> None:
    if not isinstance(value, dict) or not 1 <= len(value) <= 64:
        refuse(field + "_invalid", field + " must be a bounded nonempty object")
    for key, item in value.items():
        _bounded_string(key, 1, 128, field, refuse); _bounded_string(item, 1, 4096, field, refuse)


def _avoid_areas(value: object, refuse: Any) -> None:
    if not isinstance(value, list) or not 1 <= len(value) <= 64:
        refuse("areas_to_avoid_invalid", "areas to avoid must be a bounded nonempty list")
    pairs = []
    for area in value:
        if not isinstance(area, dict) or set(area) != {"path", "region"}:
            refuse("areas_to_avoid_invalid", "each avoid area must exactly name path and region")
        _repository_document(area["path"], refuse); _bounded_string(area["region"], 1, 1024, "area_region", refuse)
        pairs.append((area["path"], area["region"]))
    if len(set(pairs)) != len(pairs):
        refuse("areas_to_avoid_invalid", "areas to avoid must not repeat")


def _contract_retry_policy(value: object, refuse: Any) -> None:
    if not isinstance(value, dict) or set(value) != {"max_attempts", "backoff"}:
        refuse("retry_policy_invalid", "retry policy must use exact v0 fields")
    attempts = value["max_attempts"]
    if not isinstance(attempts, int) or isinstance(attempts, bool) or not 1 <= attempts <= 32:
        refuse("retry_policy_invalid", "max attempts must be bounded")
    backoff = value["backoff"]
    if not isinstance(backoff, dict) or set(backoff) != {"base_delay_ms", "cap_delay_ms", "strategy"}:
        refuse("retry_policy_invalid", "contract backoff must use exact v0 fields")
    base, cap = backoff["base_delay_ms"], backoff["cap_delay_ms"]
    if any(not isinstance(item, int) or isinstance(item, bool) for item in (base, cap)) or not 0 <= base <= cap <= 86400000:
        refuse("retry_policy_invalid", "contract backoff delays must be bounded and ordered")
    _enum(backoff["strategy"], {"fixed", "exponential"}, "backoff_strategy", refuse)


def _run_record_binding(record: Mapping[str, object], refuse: Any) -> None:
    if not isinstance(record["run_id"], str) or re.fullmatch("run-" + _UUID7, record["run_id"]) is None:
        refuse("run_id_invalid", "run_id must use the run UUIDv7 prefix")
    _run_item_id(record["item_id"], "item_id", refuse)


def _contract_replacement_fields(value: object, refuse: Any) -> None:
    allowed = {"objective", "non_goals", "areas_to_avoid", "input_hashes", "acceptance_checks", "constraints", "risk_class", "retry_policy", "dependencies"}
    if not isinstance(value, dict) or not 1 <= len(value) <= len(allowed) or not set(value) <= allowed:
        refuse("replacement_fields_invalid", "amendments may replace only a bounded nonempty task-contract field set")
    for field, replacement in value.items():
        if field == "objective":
            _bounded_string(replacement, 1, 4096, field, refuse)
        elif field in {"non_goals", "dependencies"}:
            _contract_string_list(replacement, field, 0 if field == "dependencies" else 1, 64, refuse)
        elif field == "areas_to_avoid":
            _avoid_areas(replacement, refuse)
        elif field == "input_hashes":
            _contract_hashes(replacement, field, refuse)
        elif field in {"acceptance_checks", "constraints"}:
            _contract_strings(replacement, field, refuse)
        elif field == "risk_class":
            _enum(replacement, {"low", "medium", "high", "critical"}, field, refuse)
        else:
            _contract_retry_policy(replacement, refuse)


def _dependency_edges(value: object, item_ids: object, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 8192:
        refuse("dependency_edges_invalid", "dependency_edges must contain at most 8192 edges")
    if not isinstance(item_ids, list):
        refuse("dependency_edges_invalid", "dependency edges require item ids")
    order = {item: index for index, item in enumerate(item_ids)}
    normalized = []
    for edge in value:
        if not isinstance(edge, dict) or not set(edge) <= {"source", "target", "requires", "failure_policy"} or not {"source", "target"} <= set(edge):
            refuse("dependency_edges_invalid", "each dependency edge has source, target, optional requires, and optional failure policy")
        source, target = edge["source"], edge["target"]
        _run_item_id(source, "dependency_source", refuse); _run_item_id(target, "dependency_target", refuse)
        requires = edge.get("requires", "accepted")
        _enum(requires, {"produced", "verified", "accepted"}, "requires", refuse)
        failure_policy = edge.get("failure_policy", "fail_run")
        _enum(failure_policy, {"fail_run", "skip_dependent", "continue"}, "failure_policy", refuse)
        if source == target or source not in order or target not in order or order[source] >= order[target]:
            refuse("dependency_edges_invalid", "dependency endpoints must be prior distinct run items")
        normalized.append((source, target, requires, failure_policy))
    if normalized != sorted(set(normalized)):
        refuse("dependency_edges_invalid", "dependency edges must be sorted and unique")


def _repository_document(value: object, refuse: Any) -> None:
    if not isinstance(value, str):
        refuse(
            "doc_invalid",
            "doc must be a string",
            "pass --doc as a repository-relative path",
        )
    hit = _terminal_unsafe_hit(value)
    if hit is not None:
        kind, offset = hit
        refuse(
            "doc_invalid",
            "doc contains a terminal-unsafe {0} character at offset {1}".format(
                kind, offset
            ),
            "remove control, surrogate, and bidi characters from --doc",
        )
    if not 1 <= len(value) <= 1024:
        refuse(
            "doc_invalid",
            "doc is {0} characters; cap is 1024".format(len(value)),
            "pass --doc as a repository-relative path of at most 1024 characters",
        )
    if value.startswith("/") or any(
        component in ("", ".", "..") for component in value.split("/")
    ):
        refuse(
            "doc_invalid",
            "doc must be a contained repository-relative path",
            "pass --doc as a repository-relative path with no leading slash or ..",
        )


def _bounded_note(value: object, refuse: Any) -> None:
    if not isinstance(value, str):
        refuse(
            "note_invalid",
            "note must be a string",
            "pass --note as one UTF-8 string of at most 1024 characters",
        )
    hit = _terminal_unsafe_hit(value)
    if hit is not None:
        kind, offset = hit
        refuse(
            "note_invalid",
            "note contains a terminal-unsafe {0} character at offset {1}".format(
                kind, offset
            ),
            "remove control, surrogate, and bidi characters from --note; keep it on one line",
        )
    if len(value) > 1024:
        refuse(
            "note_invalid",
            "note is {0} characters; cap is 1024".format(len(value)),
            "shorten --note to at most 1024 characters",
        )


def _bounded_string(value: object, minimum: int, maximum: int, field: str, refuse: Any) -> None:
    if not isinstance(value, str):
        refuse(
            f"{field}_invalid",
            "{0} must be a string".format(field),
            "pass {0} as a UTF-8 string within its v0 bounds".format(field),
        )
    hit = _terminal_unsafe_hit(value)
    if hit is not None:
        kind, offset = hit
        refuse(
            f"{field}_invalid",
            "{0} contains a terminal-unsafe {1} character at offset {2}".format(
                field, kind, offset
            ),
            "remove control, surrogate, and bidi characters from {0}".format(field),
        )
    if not minimum <= len(value) <= maximum:
        refuse(
            f"{field}_invalid",
            "{0} is {1} characters; bounds are {2} to {3}".format(
                field, len(value), minimum, maximum
            ),
            "pass {0} with length between {1} and {2}".format(
                field, minimum, maximum
            ),
        )


def _terminal_unsafe_hit(value: str) -> Optional[tuple[str, int]]:
    # Decoded native records usually contain ASCII. Its only unsafe scalar
    # class is Cc, so retain the exact first index with the C regex scanner.
    # Subclasses keep the original iterator behavior and Unicode scan.
    if type(value) is str and value.isascii():
        match = _ASCII_TERMINAL_CONTROL.search(value)
        return ("control", match.start()) if match is not None else None
    if type(value) is str:
        # A Unicode note can still contain long runs of safe visible ASCII.
        # Skip only that proven-safe range; classify every other scalar with
        # the same Unicode database and precedence as the original scan.
        for match in _NON_VISIBLE_ASCII.finditer(value):
            character = match.group()
            category = unicodedata.category(character)
            if category == "Cc":
                return ("control", match.start())
            if category == "Cs":
                return ("surrogate", match.start())
            if unicodedata.bidirectional(character) in _BIDI_CONTROLS:
                return ("bidi", match.start())
        return None
    for index, character in enumerate(value):
        category = unicodedata.category(character)
        if category == "Cc":
            return ("control", index)
        if category == "Cs":
            return ("surrogate", index)
        if unicodedata.bidirectional(character) in _BIDI_CONTROLS:
            return ("bidi", index)
    return None


def _terminal_unsafe(value: str) -> bool:
    return _terminal_unsafe_hit(value) is not None


def _worker_workspace_shape(value: object) -> bool:
    if not isinstance(value, str) or _terminal_unsafe(value) or not value.startswith("/"):
        return False
    components = value.split("/")
    if any(component in ("", ".", "..") for component in components[1:]):
        return False
    return (
        len(components) >= 3
        and components[-2] == "floati-work"
        and re.fullmatch("work-" + _UUID7, components[-1]) is not None
    )


def _artifact_bindings(value: object, refuse: Any) -> None:
    if not isinstance(value, list) or len(value) > 32:
        refuse("artifact_bindings_invalid", "artifact_bindings must contain at most 32 bindings")
    seen = set()
    for binding in value:
        if not isinstance(binding, dict) or set(binding) != {"repo", "sha", "doc"}:
            refuse("artifact_binding_invalid", "each artifact binding must contain repo, sha, and doc")
        _repository(binding["repo"], refuse)
        _git_sha(binding["sha"], refuse)
        _repository_document(binding["doc"], refuse)
        key = (binding["repo"], binding["sha"], binding["doc"])
        if key in seen:
            refuse("artifact_binding_duplicate", "artifact bindings must be unique")
        seen.add(key)


def _capability(value: object, refuse: Any) -> None:
    if not isinstance(value, str) or _CAPABILITY.fullmatch(value) is None:
        refuse("capability_invalid", "capability must be a bounded dotted identifier")


def _bounded_scope(value: object, refuse: Any, field: str = "scope") -> None:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 512
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        refuse(f"{field}_invalid", f"{field} must be 1 to 512 visible characters")


def _enum(value: object, values: set[str], field: str, refuse: Any) -> None:
    if not isinstance(value, str) or value not in values:
        refuse(
            f"{field}_invalid",
            f"{field} is not a v0 value",
            "pass {0} as one of the v0 values named in detail".format(field),
        )


def _automatic_epoch_decision(value: object, receipt_timestamp: object, refuse: Any) -> None:
    """Closed policy testimony for a registered node's automatic epoch roll."""
    fields = {"trigger", "policy", "observed_bytes", "observed_at",
              "epoch_started_at", "due_reasons"}
    if not isinstance(value, dict) or set(value) not in (fields, fields | {"teardown_carry"}):
        refuse("epoch_automatic_invalid", "automatic epoch decision has invalid fields")
    if "teardown_carry" in value:
        carry = value["teardown_carry"]
        if (not isinstance(carry, dict) or set(carry) != {"count", "digest"}
                or type(carry["count"]) is not int or not 0 <= carry["count"] <= 100000):
            refuse("epoch_automatic_invalid", "teardown carry commitment is malformed")
        _sha256(carry["digest"], "teardown_carry.digest", refuse)
    if (not isinstance(value["trigger"], str)
            or value["trigger"] not in {"send", "present", "drain", "retract", "ack", "stop_poll"}):
        refuse("epoch_automatic_invalid", "automatic epoch trigger is not a native activity")
    policy = value["policy"]
    if (not isinstance(policy, dict)
            or set(policy) != {"max_bytes", "max_age_days", "source"}
            or not isinstance(policy["source"], str)
            or policy["source"] not in {"shipped_default", "operator_declared"}
            or any(not isinstance(policy[field], int) or isinstance(policy[field], bool)
                   or policy[field] <= 0 for field in ("max_bytes", "max_age_days"))):
        refuse("epoch_automatic_invalid", "automatic epoch policy testimony is invalid")
    observed_bytes = value["observed_bytes"]
    if (not isinstance(observed_bytes, int) or isinstance(observed_bytes, bool)
            or not 0 <= observed_bytes <= 2**63 - 1):
        refuse("epoch_automatic_invalid", "automatic epoch byte observation is invalid")
    observed_at = _timestamp_value(value["observed_at"], "observed_at", refuse)
    if observed_at > _timestamp_value(receipt_timestamp, "timestamp", refuse):
        refuse("epoch_automatic_invalid", "automatic epoch observation follows its receipt")
    started = value["epoch_started_at"]
    if started is not None:
        started = _timestamp_value(started, "epoch_started_at", refuse)
        if started > observed_at:
            refuse("epoch_automatic_invalid", "automatic epoch start follows its observation")
    expected = []
    if observed_bytes >= policy["max_bytes"]:
        expected.append("bytes")
    if started is not None and (observed_at - started).total_seconds() >= policy["max_age_days"] * 86400:
        expected.append("age")
    if not expected or value["due_reasons"] != expected:
        refuse("epoch_automatic_invalid", "automatic epoch reasons disagree with policy observations")


def _epoch_carry_verification(record: Mapping[str, Any], refuse: Any) -> None:
    """Closed roll testimony for the exact copied message-envelope frames."""
    from .jsonl import MAX_LEDGER_RECORDS
    refuse = _inherit_refuse(refuse)
    _record_ref(record["roll_receipt_id"], "bus-epoch-roll-receipt-", "roll_receipt_id", refuse)
    _sha256(record["roll_receipt_sha256"], "roll_receipt_sha256", refuse)
    if record["schema_version"] == 1:
        count = record["envelope_count"]
        if type(count) is not int or not 0 <= count <= MAX_LEDGER_RECORDS:
            refuse("epoch_carry_verification_invalid", "carried envelope count exceeds its native bound")
        _sha256(record["digest"], "digest", refuse)
        return
    entries = record["carried_envelopes"]
    if not isinstance(entries, list) or len(entries) > MAX_LEDGER_RECORDS:
        refuse("epoch_carry_verification_invalid", "carried envelope inventory exceeds its native bound")
    identities = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"id", "sha256"}:
            refuse("epoch_carry_verification_invalid", "carried envelope inventory must contain exact id and digest pairs")
        _record_ref(entry["id"], "msg-", "carried_envelopes.id", refuse)
        _sha256(entry["sha256"], "carried_envelopes.sha256", refuse)
        identities.append(entry["id"])
    if identities != sorted(set(identities)):
        refuse("epoch_carry_verification_invalid", "carried envelope identities must be sorted and unique")
    _sha256(record["digest"], "digest", refuse)
    if record["digest"] != epoch_carry_verification_digest(entries):
        refuse("epoch_carry_verification_invalid", "carry verification digest must cover its exact envelope inventory")


def _teardown_epoch_verification(record: Mapping[str, Any], refuse: Any) -> None:
    """Closed native testimony; semantic acceptance also requires its roll commitment."""
    refuse = _inherit_refuse(refuse)
    _record_ref(record["teardown_receipt_id"], "seat-teardown-", "teardown_receipt_id", refuse)
    _record_ref(record["roll_receipt_id"], "bus-epoch-roll-receipt-", "roll_receipt_id", refuse)
    for field in ("teardown_context_sha256", "roll_receipt_sha256"):
        _sha256(record[field], field, refuse)
    if (not isinstance(record["outgoing_epoch_id"], str)
            or re.fullmatch(r"epoch-[0-9a-f]{32}", record["outgoing_epoch_id"]) is None):
        refuse("seat_teardown_epoch_verification_invalid", "outgoing epoch identity is malformed")
    report_id, report_digest = record["report_envelope_id"], record["report_envelope_sha256"]
    if (report_id is None) != (report_digest is None):
        refuse("seat_teardown_epoch_verification_invalid", "report identity and digest must be one pair")
    if report_id is not None:
        _record_ref(report_id, "msg-", "report_envelope_id", refuse)
        _sha256(report_digest, "report_envelope_sha256", refuse)
    verification = record["verification"]
    if (not isinstance(verification, dict)
            or set(verification) != {"state", "failure_code", "remedy"}
            or not isinstance(verification["state"], str)
            or verification["state"] not in {"verified", "failed"}):
        refuse("seat_teardown_epoch_verification_invalid", "verification result is not closed native testimony")
    if verification["state"] == "verified":
        if verification["failure_code"] is not None or verification["remedy"] is not None:
            refuse("seat_teardown_epoch_verification_invalid", "verified testimony cannot carry a failure or remedy")
    else:
        code, remedy = verification["failure_code"], verification["remedy"]
        if (not isinstance(code, str) or len(code) > 128
                or re.fullmatch(r"[a-z][a-z0-9_]*", code) is None):
            refuse("seat_teardown_epoch_verification_invalid", "failed testimony needs its native refusal code")
        _bounded_string(remedy, 1, 1024, "verification.remedy", refuse)
        if not remedy.strip() or _terminal_unsafe(remedy):
            refuse("seat_teardown_epoch_verification_invalid", "failed testimony needs a visible named remedy")


def _timestamp_value(value: object, field: str, refuse: Any) -> datetime:
    refuse = _inherit_refuse(refuse)
    if not isinstance(value, str) or _TIMESTAMP.fullmatch(value) is None:
        refuse(
            f"{field}_invalid",
            f"{field} must be a UTC RFC3339 timestamp",
            "pass {0} as a UTC RFC3339 timestamp".format(field),
        )
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        refuse(
            f"{field}_invalid",
            f"{field} is not a real timestamp",
            "pass {0} as a real UTC RFC3339 timestamp".format(field),
        )
        raise AssertionError("unreachable")
