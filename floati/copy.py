"""Provisional visible-string catalog and generated review ledger."""

from __future__ import annotations

from typing import Dict, Tuple


_ENTRIES: Dict[str, Tuple[str, str]] = {}
_GROK_PRODUCT = "grok-build".removesuffix("-build").title()


def register(key: str, value: str, surface: str) -> str:
    existing = _ENTRIES.get(key)
    if existing is not None and existing != (value, surface):
        raise ValueError(f"copy key {key!r} was registered with different content")
    _ENTRIES[key] = (value, surface)
    return value


README_OPENCODE_LIMIT = register(
    "readme.opencode_limit",
    "OpenCode has a headless adapter. Direct CLI resume retained its conversation "
    "after a Floati node lease expired. With an explicit free model, a governed "
    "worker completed across lease expiry; a fresh expired-node claim was refused "
    "before spawn. Governed native-session resume remains unmeasured.",
    "README compatibility",
)
README_OPENCODE_MATRIX_NOTE = register(
    "readme.opencode_matrix_note",
    "Worker completes across expiry; fresh expired claim refused; governed resume unmeasured",
    "README capability matrix note",
)

CLAUDE_INBOX_DOORBELL = register(
    "claude.inbox.doorbell", "Floati mail is waiting for this seat.",
    "Claude idle doorbell; DRAFT-OPUS 2026-10-28",
)
README_CLAUDE_INBOX = register(
    "readme.claude_inbox",
    "Idle wake uses Claude Code's undocumented session inbox socket, verified on "
    "[2.1.309](docs/evidence/claude-inbox-idle-public-2026-10-29.md).",
    "README Claude harness matrix; DRAFT-OPUS 2026-10-28",
)


EFFECT_OPERATION_INVALID_DETAIL = register(
    "effect.input.operation_id_invalid",
    "effect operation must use the effect operation UUIDv7 prefix",
    "Effect CLI refusal",
)
EFFECT_RUN_INVALID_DETAIL = register(
    "effect.input.run_id_invalid",
    "effect run filter must use the run UUIDv7 prefix",
    "Effect CLI refusal",
)
EFFECT_ATTEMPT_INVALID_DETAIL = register(
    "effect.input.attempt_id_invalid",
    "effect attempt filter must use the attempt UUIDv7 prefix",
    "Effect CLI refusal",
)
EFFECT_PLAN_DIGEST_INVALID_DETAIL = register(
    "effect.input.plan_digest_invalid",
    "compensation plan digest must be a lowercase SHA-256 digest",
    "Effect CLI refusal",
)
EFFECT_COMPENSATION_PLAN_UNAVAILABLE_DETAIL = register(
    "effect.compensation.plan_unavailable",
    "Compensation action specification is not available through this CLI.",
    "Effect CLI refusal",
)
REGISTRY_RETIRE_UNKNOWN_NODE_DETAIL = register(
    "registry.retire.unknown_node",
    "only a registered node can retire; this name has no registry row",
    "Registry retirement refusal",
)
REGISTRY_RETIRE_ALREADY_RETIRED_DETAIL = register(
    "registry.retire.already_retired",
    "this node's registry row is already retired",
    "Registry retirement refusal",
)
DOCTOR_PROFILE_INVALID_DETAIL = register(
    "doctor.profile.invalid",
    "not a doctor profile; the profiles are bus-only and orchestration",
    "Doctor CLI refusal",
)
DOCTOR_LIVE_DIRS_EXPECTED_ABSENT_DETAIL = register(
    "doctor.live_dirs.expected_absent",
    "live directories absent, as the bus-only profile expects",
    "Doctor finding row",
)
DOCTOR_DISK_WATCH_REMEDIATION = register(
    "doctor.disk_watch.below_floor",
    "Free space is below the stated fleet floor. Doctor reports; it does not delete.",
    "Doctor finding row",
)
DOCTOR_DISK_WATCH_UNMEASURED = register(
    "doctor.disk_watch.cannot_measure",
    "Host free space or a fleet tree could not be measured. Doctor reports; it does not delete.",
    "Doctor finding row",
)
GH_AUTHENTICATION_REMEDY = register(
    "intake.github.authentication_absent",
    "Floati does not read gh auth login credentials; export GH_TOKEN or GITHUB_TOKEN.",
    "GitHub intake refusal and help",
)
BOARD_EVENT_ROOT_UNAVAILABLE_DETAIL = register(
    "tui.event.root_unavailable",
    "Board event root must be one existing absolute directory",
    "Live Board refusal",
)
BOARD_EVENT_SOURCE_UNSUPPORTED_DETAIL = register(
    "tui.event.source_unsupported",
    "live Board requires kqueue or inotify filesystem events",
    "Live Board refusal",
)
BOARD_EVENT_WATCH_UNAVAILABLE_DETAIL = register(
    "tui.event.watch_unavailable",
    "live Board could not establish complete durable-root event coverage",
    "Live Board refusal",
)

WAKE_DAEMON_INACTIVE_DISPLAY = register(
    "wake.daemon.inactive",
    "wake daemon is inactive; no active consent exists.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_BOUND_DISPLAY = register(
    "wake.daemon.bound",
    "exact Cursor session binding recorded.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_GROK_BOUND_DISPLAY = register(
    "wake.daemon.grok_bound",
    f"exact {_GROK_PRODUCT} session binding recorded.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_ZCODE_BOUND_DISPLAY = register(
    "wake.daemon.zcode_bound",
    "exact zcode session binding recorded.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_CONSENTED_DISPLAY = register(
    "wake.daemon.consented",
    "wake daemon consent is active for this exact coordinate.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_INSTALLED_DISPLAY = register(
    "wake.daemon.installed",
    "exact wake daemon LaunchAgent is installed but not started.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_SYSTEMD_INSTALLED_DISPLAY = register(
    "wake.daemon.systemd_installed",
    "exact wake daemon user unit is installed but not started.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_RUNNING_DISPLAY = register(
    "wake.daemon.running",
    "exact wake daemon is running.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_STOPPED_DISPLAY = register(
    "wake.daemon.stopped",
    "exact wake daemon is stopped.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_REMOVED_DISPLAY = register(
    "wake.daemon.removed",
    "exact wake daemon LaunchAgent was removed.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_SYSTEMD_REMOVED_DISPLAY = register(
    "wake.daemon.systemd_removed",
    "exact wake daemon user unit was removed.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_REVOKED_DISPLAY = register(
    "wake.daemon.revoked",
    "wake daemon consent was revoked.",
    "Wake daemon lifecycle",
)
WAKE_DAEMON_FILE_KEPT_DISPLAY = register(
    "wake.daemon.file_kept",
    "Consent is withdrawn. Floati could not prove that the job stopped, so its file stays: {path}. "
    "To finish, run: {command}",
    "Wake daemon revoke, the stop is not proven; DRAFT-OPUS 2026-12-24",
)
WAKE_DAEMON_NOT_REMOVED_DISPLAY = register(
    "wake.daemon.not_removed",
    "Floati could not prove that the job stopped, so nothing was removed. Its file stays: {path}. "
    "To try again, run: {command}",
    "Wake daemon remove, the stop is not proven; OPUS-RULED 2026-12-24",
)
WAKE_DAEMON_STILL_RUNNING_DISPLAY = register(
    "wake.daemon.still_running",
    "Consent is withdrawn, but the job still runs. To stop it and remove its file, run: {command}",
    "Wake daemon status, a revoke did not finish; OPUS-RULED 2026-12-24",
)
WAKE_DAEMON_MAYBE_RUNNING_DISPLAY = register(
    "wake.daemon.maybe_running",
    "Consent is withdrawn. Floati cannot tell whether the job still runs. To stop it and remove its file, run: {command}",
    "Wake daemon status, a revoke did not finish; OPUS-RULED 2026-12-24",
)
WAKE_DAEMON_UNKNOWN_DISPLAY = register(
    "wake.daemon.unknown",
    "wake daemon process state is unknown.",
    "Wake daemon lifecycle",
)

TUI_DOOR_COPY = {
    "tui.door.hints": register(
        "tui.door.hints",
        "arrows/digits choose · Enter continue · Esc back",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.node_prompt": register(
        "tui.door.node_prompt", "Node id", "TUI onboarding door; DRAFT"
    ),
    "tui.door.harness_prompt": register(
        "tui.door.harness_prompt", "Harness", "TUI onboarding door; DRAFT"
    ),
    "tui.door.lease_prompt": register(
        "tui.door.lease_prompt", "Lease minutes", "TUI onboarding door; DRAFT"
    ),
    "tui.door.text_input_prefix": register(
        "tui.door.text_input_prefix", "> ", "TUI onboarding door; DRAFT"
    ),
    "tui.door.lifetime_title": register(
        "tui.door.lifetime_title",
        "Choose node lifetime",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.preview_title": register(
        "tui.door.preview_title",
        "Review exact ledger records",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.permanent_label": register(
        "tui.door.permanent_label", "Permanent", "TUI onboarding door; DRAFT"
    ),
    "tui.door.permanent_detail": register(
        "tui.door.permanent_detail",
        "No automatic expiry.",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.temporary_label": register(
        "tui.door.temporary_label", "Temporary", "TUI onboarding door; DRAFT"
    ),
    "tui.door.temporary_detail": register(
        "tui.door.temporary_detail",
        "Requires a bounded lease.",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.commit_label": register(
        "tui.door.commit_label",
        "Commit these records",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.commit_detail": register(
        "tui.door.commit_detail",
        "Append the previewed records once.",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.back_label": register(
        "tui.door.back_label", "Back", "TUI onboarding door; DRAFT"
    ),
    "tui.door.back_detail": register(
        "tui.door.back_detail",
        "Revise the preceding answer.",
        "TUI onboarding door; DRAFT",
    ),
    "tui.door.interactive_terminal_required": register(
        "tui.door.interactive_terminal_required",
        "onboarding doors require interactive stdin and stderr",
        "TUI onboarding door refusal",
    ),
    "tui.door.viewport_too_small": register(
        "tui.door.viewport_too_small",
        "the onboarding frame does not fit the measured terminal viewport",
        "TUI onboarding door refusal",
    ),
    "tui.door.input_closed": register(
        "tui.door.input_closed",
        "onboarding input ended before confirmation",
        "TUI onboarding door refusal",
    ),
    "tui.door.controller_invalid": register(
        "tui.door.controller_invalid",
        "onboarding requires one door controller",
        "TUI onboarding door refusal",
    ),
    "tui.door.solo_fully_flagged_remedy": register(
        "tui.door.solo_fully_flagged_remedy",
        "floati init --root ROOT --solo NODE --harness HARNESS",
        "TUI onboarding door remedy",
    ),
    "tui.door.node_add_fully_flagged_remedy": register(
        "tui.door.node_add_fully_flagged_remedy",
        "floati node add --root ROOT --node NODE --harness HARNESS --lifetime permanent|temporary [--lease-minutes N]",
        "TUI onboarding door remedy",
    ),
    "tui.door.option_invalid": register(
        "tui.door.option_invalid",
        "door options require ids, labels, and details",
        "TUI onboarding door refusal",
    ),
    "tui.door.frame_option_invalid": register(
        "tui.door.frame_option_invalid",
        "door frame requires unique options and one focused option",
        "TUI onboarding door refusal",
    ),
    "tui.door.width_invalid": register(
        "tui.door.width_invalid",
        "onboarding doors require at least 40 terminal columns",
        "TUI onboarding door refusal",
    ),
    "tui.door.color_tier_invalid": register(
        "tui.door.color_tier_invalid",
        "door color tier must be 256, 16, or mono",
        "TUI onboarding door refusal",
    ),
    "tui.door.title_invalid": register(
        "tui.door.title_invalid",
        "door title must be non-empty text",
        "TUI onboarding door refusal",
    ),
    "tui.door.body_invalid": register(
        "tui.door.body_invalid",
        "door body rows must be text",
        "TUI onboarding door refusal",
    ),
    "tui.door.text_invalid": register(
        "tui.door.text_invalid",
        "this onboarding text step requires non-empty text",
        "TUI onboarding door refusal",
    ),
    "tui.door.preview_invalid": register(
        "tui.door.preview_invalid",
        "exact preview can be attached once at the preview step",
        "TUI onboarding door refusal",
    ),
    "tui.door.key_invalid": register(
        "tui.door.key_invalid",
        "door keys must be text",
        "TUI onboarding door refusal",
    ),
    "tui.door.solo_text_invalid": register(
        "tui.door.solo_text_invalid",
        "solo onboarding requires explicit node and harness text",
        "TUI onboarding door refusal",
    ),
    "tui.door.output_invalid": register(
        "tui.door.output_invalid",
        "node add onboarding requires a preview output",
        "TUI onboarding door refusal",
    ),
    "tui.door.preview_required": register(
        "tui.door.preview_required",
        "node add requires the preview decision step",
        "TUI onboarding door refusal",
    ),
    "tui.door.terminal_io_failed": register(
        "tui.door.terminal_io_failed",
        "the onboarding terminal could not complete its I/O lifecycle",
        "TUI onboarding door refusal",
    ),
    "tui.door.cancelled": register(
        "tui.door.cancelled",
        "onboarding was cancelled before commit",
        "TUI onboarding door refusal",
    ),
    "tui.door.solo_flags_conflict": register(
        "tui.door.solo_flags_conflict",
        "no-value --solo does not compose with harness or governance flags",
        "TUI onboarding door refusal",
    ),
    "tui.door.harness_requires_solo": register(
        "tui.door.harness_requires_solo",
        "--harness requires --solo",
        "TUI onboarding door refusal",
    ),
    "tui.door.node_add_shape_invalid": register(
        "tui.door.node_add_shape_invalid",
        "node add requires either no flags or the complete flagged shape",
        "TUI onboarding door refusal",
    ),
    "tui.door.tide_fields_incomplete": register(
        "tui.door.tide_fields_incomplete",
        "optional tide step requires metric, threshold, and action together",
        "TUI onboarding door refusal",
    ),
    "tui.door.node_add_commit_failed_prefix": register(
        "tui.door.node_add_commit_failed_prefix",
        "node add commit: ",
        "TUI onboarding door degraded detail",
    ),
    "tui.door.solo_config_preview": register(
        "tui.door.solo_config_preview",
        "solo configuration exact bytes:",
        "TUI onboarding door preview",
    ),
    "tui.door.solo_registry_preview": register(
        "tui.door.solo_registry_preview",
        "registry entry exact values:",
        "TUI onboarding door preview",
    ),
    "tui.door.solo_authority_preview": register(
        "tui.door.solo_authority_preview",
        "authority grant exact values:",
        "TUI onboarding door preview",
    ),
}


def copy_ledger_markdown() -> str:
    from . import brand  # noqa: F401 - import registers brand labels
    from . import colleague_frame  # noqa: F401 - import registers the presentation frame
    from . import cross_address  # noqa: F401 - import registers the peer ask and send copy
    from . import cross_channel  # noqa: F401 - import registers the reply channel refusal copy
    from . import cross_inbox  # noqa: F401 - import registers the remote message presentation copy
    from . import cross_journal  # noqa: F401 - import registers the restored-root refusal copy
    from . import cross_listen  # noqa: F401 - import registers the listen plan, panel and listener copy
    from . import cross_unit  # noqa: F401 - import registers C3's listener variants, status rows, uninstall
    from . import cross_optin  # noqa: F401 - import registers the disable result copy
    from . import cross_pair_installed  # noqa: F401 - import registers the unpair and status copy
    from . import cross_pair_material  # noqa: F401 - import registers the copy for a key folder that nothing names
    from . import cross_python  # noqa: F401 - import registers the copy for the Python a person chooses
    from . import cross_ssh_producer  # noqa: F401 - import registers the SSH qualification copy
    from . import graph_render  # noqa: F401 - import registers graph labels
    from . import helptext  # noqa: F401 - import registers the static help bank
    from . import registry  # noqa: F401 - import registers retirement refusal copy
    from . import setup_screen  # noqa: F401 - import registers what setup says on a terminal
    from . import doctor  # noqa: F401 - import registers doctor profile copy
    from . import replay_render  # noqa: F401 - import registers replay labels
    from . import tui_ask  # noqa: F401 - import registers live board ask copy
    from . import tui_doors  # noqa: F401 - import registers TUI door copy consumers
    from . import tui_doctor  # noqa: F401 - import registers doctor TTY copy
    from . import tui_render  # noqa: F401 - import registers TUI labels

    lines = [
        "# Copy ledger",
        "",
        "Status: `ARCHITECT VOICE PASS 2026-08-28 (wave 3, full DRAFT restamp)` — the catalog below is voice-passed.",
        "Shipped strings carry no provenance marker (voice pass 2026-08-29). `DRAFT` in the",
        "Surface column means copy awaiting restamp, never approved copy.",
        "",
        "Generated from the product-visible string catalog. Function labels are",
        "permitted by `HM1_BRIEF.md`.",
        "",
        "| Key | String | Surface |",
        "| --- | --- | --- |",
    ]
    for key, (value, surface) in sorted(_ENTRIES.items()):
        escaped = value.replace("|", "\\|").replace("\n", "<br>")
        lines.append(f"| `{key}` | {escaped} | {surface} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    print(copy_ledger_markdown(), end="")
    return 0


if __name__ == "__main__":
    from .copy import main as canonical_main

    raise SystemExit(canonical_main())
