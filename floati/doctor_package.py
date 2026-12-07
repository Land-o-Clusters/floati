"""Read-only Doctor checks for a wheel or uv tool installation."""

from __future__ import annotations

from base64 import urlsafe_b64encode
import hashlib
from importlib import metadata
import os
from pathlib import Path
import site
from stat import S_ISREG
import sysconfig

from .claude_hook_install import project_claude_installed_hook_findings
from .codex_hook_trust import observe_codex_waiter_hooks
from .doctor import _exception_finding, _finding, project_root_layout_findings
from .errors import IntegrityFailure, ProtocolRefusal
from .registry import read_registry_compatible
from .root import resolve_command_root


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
    try:
        _records, unrecognized, _versions = read_registry_compatible(root)
    except (IntegrityFailure, ProtocolRefusal) as exc:
        findings.append(_exception_finding(exc, "error", str(root.path)))
    else:
        findings.append(_finding(
            "registry_unrecognized" if unrecognized else "registry_valid",
            "warning" if unrecognized else "ok",
            str(root.path),
            "The registry contains unrecognized kinds." if unrecognized else "The registry is readable.",
        ))
    findings.extend(project_claude_installed_hook_findings(root))
    return str(root.path)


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
        trust = observe_codex_waiter_hooks(hooks, config)
    except FileNotFoundError:
        trust = []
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
    for row in trust:
        armed = row["hook_armed"]
        finding = _finding(
            "codex_wait_hook_trust", "ok" if armed else "warning", row["hook_trust_key"],
            "The Codex Stop hook is armed." if armed else "The Codex Stop hook is present and unarmed.",
            row["hook_trust_remediation"],
        )
        finding.update(row)
        findings.append(finding)


def installed_doctor(root, *, codex_hooks=None, codex_config=None):
    findings = []
    distribution = _check_distribution(findings)
    _check_home_and_hooks(codex_hooks, codex_config, findings)
    selected_root = _check_bus_root(root, findings)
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
