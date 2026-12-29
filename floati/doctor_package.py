"""Read-only Doctor checks for a wheel or uv tool installation."""

from __future__ import annotations

from base64 import urlsafe_b64encode
from datetime import datetime
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import shlex
import site
from stat import S_ISREG
import sysconfig

from .archive_consumption_replay import _ack_index
from .claude_hook_install import project_claude_installed_hook_findings
from .codex_hook_install import parse_waiter_stop_argv
from .codex_hook_trust import observe_codex_waiter_hooks
from .cursor_presentations import _presentation_groups
from .doctor import (
    _exception_finding, _finding, project_cross_pin_findings, project_root_layout_findings, project_timing_findings,
)
from .errors import IntegrityFailure, ProtocolRefusal
from .events import EventLog
from .jsonl import read_records_snapshot
from .records import WAKE_HOLD_KINDS
from .registry import read_registry_compatible
from .registry_prefix import _roster
from .root import resolve_command_root
from .seat_board import _validate_progress
from .stop_hold import StopHoldLedger


_REINSTALL = "Reinstall Floati with the same package tool, then rerun doctor."


def _check_distribution(findings):
    package = {"version": None, "entry_point": None}
    try:
        distribution = metadata.distribution("floati")
        installed_module = distribution.locate_file("floati/_runtime/floati/doctor_package.py")
        if installed_module.resolve(strict=True) != Path(__file__).resolve(strict=True):
            raise ValueError("distribution does not own the running runtime")
        version = distribution.version
        if not version:
            raise ValueError("distribution version is missing")
    except (OSError, ValueError, metadata.PackageNotFoundError):
        findings.append(_finding(
            "installed_distribution_unavailable", "error", "floati",
            "Could not establish the installed Floati distribution and version.", _REINSTALL,
        ))
        return package

    package["version"] = version
    findings.append(_finding("installed_distribution", "ok", "floati", version))
    launcher = Path(sysconfig.get_path("scripts")) / "floati"
    try:
        entry, = (entry for entry in distribution.entry_points
                  if entry.group == "console_scripts" and entry.name == "floati")
        package["entry_point"] = entry.value
        if entry.value != "floati:main":
            raise ValueError("console script target does not match the distribution")
        allowed_launchers = {launcher, Path(site.getuserbase()) / "bin/floati"}
        record, = (file for file in distribution.files or () if file.name == "floati"
                   and Path(os.path.abspath(file.locate())) in allowed_launchers)
        launcher = Path(os.path.abspath(record.locate()))
        fd = os.open(launcher, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            mode = os.fstat(stream.fileno()).st_mode
            if not S_ISREG(mode) or not os.access(launcher, os.X_OK):
                raise ValueError("console script is not an executable regular file")
            contents = stream.read(65537)
        if not contents or len(contents) > 65536 or len(contents) != record.size:
            raise ValueError("console script size does not match its installed RECORD")
        digest = urlsafe_b64encode(hashlib.sha256(contents).digest()).decode("ascii").rstrip("=")
        if record.hash is None or record.hash.mode != "sha256" or record.hash.value != digest:
            raise ValueError("console script digest does not match its installed RECORD")
    except (OSError, ValueError) as exc:
        findings.append(_finding(
            "installed_entry_point_invalid", "error", str(launcher),
            exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc), _REINSTALL,
        ))
    else:
        findings.append(_finding(
            "installed_entry_point", "ok", str(launcher),
            "The executable and console script declaration match the installed distribution.",
        ))
    return package


def _session_findings(root, node):
    """Read session testimony only. A node-wide delivery has no acting session."""
    sessions = {}
    for directory, kind in (
        ("codex-wait-session", "codex_wait_session_receipt"),
        ("stop-holds", "stop_hold_receipt"),
        ("wakes", "wake_attempt_receipt"),
        ("cursor-presentations", "cursor_presentation_receipt"),
        ("acks", "ack_receipt"),
        ("seat-board", "seat_board_receipt"),
    ):
        path = Path("receipts") / directory / (node + ".jsonl")
        try:
            rows = (StopHoldLedger(root).read(node) if directory == "stop-holds" else
                    read_records_snapshot(root, path, allowed_kinds={kind}))
            owner = "recipient" if directory == "acks" else "node_id"
            if any(row[owner] != node for row in rows):
                raise ValueError("receipt belongs to a different node")
            if directory == "cursor-presentations":
                _presentation_groups(rows, node)
            elif directory == "seat-board":
                groups = {}
                for row in rows:
                    groups.setdefault(row["idempotency_key"], []).append(row)
                for group in groups.values():
                    _validate_progress(group)
            elif directory == "acks" and rows:
                # CLI and MCP share the ordinary inbox plane. Only an ACK
                # joined to delivered mail can supply the acting session.
                deliveries = read_records_snapshot(
                    root, Path("receipts/deliveries") / path.name, allowed_kinds=set(WAKE_HOLD_KINDS))
                events, _ = EventLog(root).compatible_event_records(snapshot=True)
                _ack_index(root.tenant_id, node, None, events, deliveries, rows)
                rows = [row for row in rows if "acting_session_id" in row]
        except (IntegrityFailure, ProtocolRefusal, OSError, ValueError):
            # DRAFT-OPUS 2026-12-11
            yield _finding("session_observation_unavailable", "warning", str(path),
                           "Session activity is UNKNOWN. Check the unreadable or inconsistent receipt ledger.")
            return
        for row in rows:
            activity = sessions.setdefault(row["acting_session_id"], {})
            if row.get("phase") == "start" or (
                row.get("outcome") == "woke" and row["decision_receipt_id"].startswith("wake-hold-")
            ):
                # A native wake cites the presentation following the Stop start.
                # Counting it again would move the dispatch time to after the drain.
                action = "last_dispatch"
            elif directory == "acks" or row.get("step") == "completed" or (
                row.get("phase") == "flushed" and row["delivery_receipt_id"].startswith("delivery-")
            ):
                action = "last_drain"
            else:
                continue
            stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
            if action not in activity or stamp >= activity[action][0]:
                evidence = {key: row[key] for key in ("kind", "timestamp")}
                evidence["receipt_id"] = row["id"]
                activity[action] = stamp, evidence

    for session, activity in sorted(sessions.items()):
        def stamp_for(action):
            return activity[action][1]["timestamp"] if action in activity else "UNKNOWN"

        # DRAFT-OPUS 2026-12-11
        finding = _finding(
            "session_observation", "info", node,
            f"Session {json.dumps(session)} · last dispatch {stamp_for('last_dispatch')} · "
            f"last drain {stamp_for('last_drain')}",
        )
        finding.update(session_id=session, node_id=node)
        for action in ("last_dispatch", "last_drain"):
            finding[action] = activity[action][1] if action in activity else "UNKNOWN"
        yield finding


def _check_bus_root(explicit_root, findings):
    if explicit_root is None and not os.environ.get("FLOATI_BUS_ROOT"):
        findings.append(_finding(
            "bus_root_unselected", "info", "bus root",
            "No root is selected. Pass --root PATH to inspect a fleet.",
        ))
        return None
    try:
        root = resolve_command_root(explicit_root)
    except ProtocolRefusal as exc:
        findings.append(_exception_finding(exc, "error", "bus root"))
        return None
    findings.append(_finding("root_valid", "ok", str(root.path), "Direct-home root is valid."))
    findings.extend(project_root_layout_findings(root))
    findings.extend(project_timing_findings(root))
    findings.extend(project_cross_pin_findings(root))
    try:
        records, unrecognized, _versions = read_registry_compatible(root)
    except (IntegrityFailure, ProtocolRefusal) as exc:
        findings.append(_exception_finding(exc, "error", str(root.path)))
    else:
        findings.append(_finding(
            "registry_unrecognized" if unrecognized else "registry_valid",
            "warning" if unrecognized else "ok",
            str(root.path),
            "The registry contains unrecognized kinds." if unrecognized else "The registry is readable.",
        ))
        for node, *_ in _roster(records):
            findings.extend(_session_findings(root, node))
    from .doctor import project_wake_daemon_health
    findings.extend(project_wake_daemon_health(root, currency_current=True))
    findings.extend(project_claude_installed_hook_findings(root))
    return str(root.path)


def _awaits_trust(row, definition):
    """Whether one hook is whole and only waits for the person to trust it in Codex.

    A changed or switched-off hook, one that Codex would run but that no longer exists,
    and one whose fleet folder is gone are faults and stay warnings.
    """
    if row["hook_trust_status"] != "untrusted" or row["hook_enabled"] is not True:
        return False
    group = json.loads(definition)["hooks"]["Stop"][row["hook_group_index"]]
    parsed = parse_waiter_stop_argv(shlex.split(group["hooks"][0]["command"]))
    return parsed is not None and parsed[0].is_file() and parsed[1].is_dir()


def _check_home_and_hooks(codex_hooks, codex_config, findings):
    try:
        home = Path.home().resolve(strict=True)
        if not home.is_dir():
            raise ValueError("HOME is not a directory")
    except (OSError, RuntimeError, ValueError):
        findings.append(_finding(
            "installed_home_invalid", "error", "HOME", "HOME is not a readable directory.",
            "Set HOME to your account home directory and rerun doctor.",
        ))
        return
    findings.append(_finding("installed_home", "ok", str(home), "Account home is available."))
    codex_home = Path(os.environ.get("CODEX_HOME", home / ".codex"))
    hooks = Path(codex_hooks) if codex_hooks is not None else codex_home / "hooks.json"
    try:
        hooks = hooks.expanduser()
        config = Path(codex_config).expanduser() if codex_config is not None else None
        if not hooks.is_absolute():
            raise ValueError("relative hooks path")
        hooks.lstat()
        definition = b"" if hooks.is_symlink() else hooks.read_bytes()
        trust = observe_codex_waiter_hooks(hooks, config, definition=definition)
        waiting = [_awaits_trust(row, definition) for row in trust]
    except FileNotFoundError:
        trust, waiting = [], []
        if codex_hooks is not None or codex_config is not None:
            findings.append(_finding(
                "codex_wait_hook_unavailable", "warning", str(hooks), "The requested Codex hook file is missing.",
            ))
            return
    except (OSError, ProtocolRefusal, RuntimeError, ValueError):
        findings.append(_finding(
            "codex_wait_hook_unavailable", "warning", str(hooks),
            "Could not read the Codex hook or its trust state.",
            "Check the Codex hooks and trust configuration paths and rerun doctor.",
        ))
        return
    if not trust:
        findings.append(_finding(
            "codex_wait_hook_absent", "info", str(hooks), "No Floati Codex Stop hook was found.",
        ))
    for row, untrusted in zip(trust, waiting):
        armed = row["hook_armed"]
        finding = _finding(
            "codex_wait_hook_trust", "ok" if armed else "info" if untrusted else "warning", row["hook_trust_key"],
            "The Codex Stop hook is armed." if armed
            else "New messages do not wake Codex yet." if untrusted
            else "The Codex Stop hook is present and unarmed.",
            row["hook_trust_remediation"],
        )
        from .doctor import waiter_runtime_finding
        runtime = waiter_runtime_finding(hooks, row)
        if runtime is not None:
            findings.append(runtime)
        finding.update(row)
        findings.append(finding)


def installed_doctor(root, *, codex_hooks=None, codex_config=None):
    findings = []
    distribution = _check_distribution(findings)
    _check_home_and_hooks(codex_hooks, codex_config, findings)
    selected_root = _check_bus_root(root, findings)
    # DRAFT-OPUS 2026-12-11
    observed = any(row["code"] == "session_observation" for row in findings)
    fleet_scope = "No fleet inspected."
    if selected_root:
        if any(row["code"] in ("registry_valid", "registry_unrecognized") for row in findings):
            fleet_scope = "Selected root layout, registry and active-node session receipts."
        else:
            fleet_scope = "Fleet layout and registry. Session checks require a readable registry."
    scope = _finding(
        "package_doctor_scope", "info", "package",
        f"Package, home and hook configuration. {fleet_scope} "
        + ("Session activity is UNKNOWN. " if not observed else "")
        + "Mail cache verification and loopback probe skipped. Both require --source PATH.",
    )
    scope.update(cache_checked=False, probe_run=False,
                 session_observations="reported" if observed else "UNKNOWN")
    findings.append(scope)
    source_step = "Rerun doctor with --source PATH to inspect a source checkout."
    for subject, detail, step in (
        ("installer_shadow", "Source installer shadow requires a source install.", source_step),
        ("deploy_currency", "Ref currency requires a source checkout.", None),
        ("manifest_exact_set", "Tracked file membership requires a source checkout.", None),
    ):
        findings.append(_finding("not_applicable_without_source", "info", subject, detail, step))
    degraded = any(row["severity"] in ("warning", "error") for row in findings)
    return {
        "schema_version": 1,
        "diagnostic_version": "0",
        "state": "degraded" if degraded else "healthy",
        "root": selected_root,
        "source": None,
        "ref": None,
        "installed_distribution": distribution,
        "findings": findings,
        "unrecognized_kinds": [],
        "fleet_update": {"state": "unavailable"},
    }, 35 if degraded else 0
