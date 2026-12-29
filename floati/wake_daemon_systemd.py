"""Digest-bound systemd user-unit lifecycle for one wake daemon."""

from __future__ import annotations

import hashlib
import ctypes
import errno
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Mapping, Optional

from .errors import DurabilityFailure, ProtocolRefusal
from .ids import uuid7_hex
from .jsonl import read_records_snapshot
from .root import FloatiRoot
from .wake_daemon_contract import (
    DAEMON_KINDS,
    AdapterBindingStore,
    DaemonConsentLedger,
    DaemonCoordinate,
    DaemonLifecycleLedger,
)
from .wake_daemon_launchd import (
    start_preview,
    StopProof, keep_unproven, revocable_consent, stop_for_removal, wait_for_stop_proof,
)


SystemctlRunner = Callable[[tuple[str, ...]], subprocess.CompletedProcess[str]]
SystemctlLocator = Callable[[], Optional[str]]
SYSTEMCTL_CANDIDATES = ("/usr/bin/systemctl", "/bin/systemctl")

# Same refusal, same missing remedy, same cause as the LaunchAgent's - the unit
# binds the absolute path of the executable that installed it, here in
# ExecStart rather than ProgramArguments[0]. Named separately instead of
# shared, because a remedy that tells a reader to look in the wrong file is
# worse than no remedy: on this platform there is no plist.
SUPERVISOR_DIGEST_MISMATCH_REMEDY = (
    "the installed unit names the absolute path of the executable that "
    "installed it: read ExecStart in {path} and run this verb from that "
    "checkout, or install the one you want with 'floati wake daemon install "
    "--root {root} --as {node} --harness {harness}'"
)


def _default_runner(argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), capture_output=True, text=True, check=False, timeout=10
    )


def _default_pid_alive(pid: int) -> bool:
    """True while the process exists; ESRCH is the only proven absence."""

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists; this user merely cannot signal it.
        return True
    return True


def _main_pid_value(stdout: str) -> Optional[int]:
    """`systemctl show -p MainPID --value` prints one bare pid, 0 when none."""

    try:
        value = int(stdout.strip())
    except ValueError:
        return None
    return None if value == 0 else value


def systemd_says_stopped(answer: Optional[subprocess.CompletedProcess[str]]) -> bool:
    """Whether one `systemctl is-active` answer says that the unit does not run.

    The exit code alone does not: a unit that is still stopping, or that waits for its next restart, also
    ends with 3, and an unreachable manager ends with 1. The word decides. A unit systemd has not loaded
    is "inactive" with 4 on systemd 255, and "unknown" on others.
    """
    return (answer is not None and answer.returncode in (3, 4)
            and str(answer.stdout).strip() in ("inactive", "failed", "unknown"))


def prove_systemd_stop(ask, main_pid, stop, pid_alive) -> StopProof:
    """Stop one user unit and prove it, for every caller that stops one; the twin of `prove_launchd_stop`.

    `ask` runs `is-active`, `main_pid` asks for the unit's process and `stop` asks systemd to stop it. Any answer
    may be None. Every process seen from the first question to the last must be gone as well.
    """
    seen: list = []

    def question():
        answer = ask()
        if systemd_says_stopped(answer):
            return True, answer.returncode, None
        shown = main_pid()
        pid = _main_pid_value(str(shown.stdout)) if shown is not None and shown.returncode == 0 else None
        if pid is not None and pid not in seen:
            seen.append(pid)
        return False, None if answer is None else answer.returncode, pid

    stopped, first, last_pid = question()
    last, absent = first, stopped
    if not stopped:
        stop()

        def gone() -> bool:
            nonlocal stopped, last, last_pid
            stopped, last, last_pid = question()
            return stopped

        wait_for_stop_proof(gone)
    alive = tuple(pid for pid in seen if pid_alive(pid))
    return StopProof(stopped and not alive, first, last, last_pid, tuple(seen), alive, absent)


def _default_systemctl_locator() -> Optional[str]:
    for candidate in SYSTEMCTL_CANDIDATES:
        path = Path(candidate)
        if path.exists() or path.is_symlink():
            return candidate
    return None


def _quote_exec_start(parts: list[str]) -> str:
    quoted = []
    for part in parts:
        escaped = (
            part.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        )
        quoted.append(f'"{escaped}"')
    return " ".join(quoted)


def installed_unit_directories(
    root: FloatiRoot, node_id: str, harness: str, unit_path: Path, plist_digest: str
) -> list[dict]:
    """Read install ownership, including testimony retained by lifecycle rolls.

    Legacy installs have no directory ownership and therefore authorize no
    directory removal. The unit's exact parent chain bounds every candidate.
    """
    relative = Path("receipts/wake-daemon") / f"{node_id}.jsonl"
    digest = unit_path.name.removeprefix("floati-wake-").removesuffix(".service")

    def paths():
        yield relative
        directory = root.path / "receipts" / "wake-daemon"
        pattern = re.compile(re.escape(node_id) + r"\.(\d{8}T\d{6}Z)(?:-(\d+))?\.jsonl")
        archives = []
        for path in directory.glob(f"archive-*/{node_id}.*.jsonl"):
            match = pattern.fullmatch(path.name)
            if match is not None:
                archives.append(((match[1], int(match[2] or 0)), path))
        for _, path in sorted(archives, reverse=True):
            yield path.relative_to(root.path)

    ownership = {}
    for path in paths():
        rows = read_records_snapshot(root, path, allowed_kinds=DAEMON_KINDS)
        # Append order, including archive suffix order, is authority. A roll
        # between the install and ownership append may put them in two files.
        for row in reversed(rows):
            if (row.get("node_id") != node_id or row.get("harness") != harness
                    or row.get("coordinate_digest") != digest):
                continue
            if row["kind"] == "wake_daemon_directory_ownership_record":
                if row["unit_path"] == str(unit_path) and row["unit_digest"] == plist_digest:
                    ownership.setdefault(row["lifecycle_receipt_id"], row)
            elif row["kind"] == "wake_daemon_lifecycle_receipt" and row["event"] in {"installed", "removed"}:
                if row["event"] != "installed" or row["plist_digest"] != plist_digest:
                    return []
                candidates = set(list(unit_path.parents)[:3])
                return [dict(item) for item in ownership.get(row["id"], {}).get("created_directories", [])
                        if Path(item["path"]) in candidates]
    return []


def _rename_directory_noreplace(parent_fd: int, source: str, target: str) -> None:
    """Move a directory under its held parent without replacing a raced name."""
    library = ctypes.CDLL(None, use_errno=True)
    rename, flag = getattr(library, "renameatx_np", None), 4
    if rename is None:
        rename, flag = getattr(library, "renameat2", None), 1
    if rename is None:
        raise OSError(errno.ENOTSUP, "exclusive directory rename is unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent_fd, os.fsencode(source), parent_fd, os.fsencode(target), flag) != 0:
        error = ctypes.get_errno() or errno.EIO
        raise OSError(error, os.strerror(error), target)


def remove_created_unit_directories(unit_path: Path, created: list[dict]) -> None:
    """Remove empty, still-identical owned parents without following symlinks."""
    candidates = set(list(unit_path.parents)[:3])
    for item in sorted(created, key=lambda row: len(Path(row["path"]).parts), reverse=True):
        path = Path(item["path"])
        if path not in candidates:
            continue
        parent_fd = None
        quarantine = None
        try:
            parent_fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
            for part in path.parent.parts[1:]:
                child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                   dir_fd=parent_fd)
                os.close(parent_fd)
                parent_fd = child_fd
            directory_fd = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                   dir_fd=parent_fd)
            try:
                current = os.fstat(directory_fd)
                if ((current.st_dev, current.st_ino) != (item["device"], item["inode"])
                        or os.listdir(directory_fd)):
                    continue
            finally:
                os.close(directory_fd)
            quarantine = f".{path.name}.{uuid7_hex()}.remove"
            _rename_directory_noreplace(parent_fd, path.name, quarantine)
            moved = os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISDIR(moved.st_mode) and (moved.st_dev, moved.st_ino) == (item["device"], item["inode"]):
                os.rmdir(quarantine, dir_fd=parent_fd)
        except OSError:
            # A shared, replaced, missing, or nonempty directory is retained.
            continue
        finally:
            if parent_fd is not None:
                if quarantine is not None:
                    try:
                        os.stat(quarantine, dir_fd=parent_fd, follow_symlinks=False)
                        _rename_directory_noreplace(parent_fd, quarantine, path.name)
                    except OSError:
                        pass
                os.close(parent_fd)


def exec_start_words(value: str) -> list[str]:
    """The words of an ExecStart line as `_quote_exec_start` wrote them, or as plain words."""
    return [re.sub(r"\\(.)", r"\1", found[1]) if found[2] is None else found[2]
            for found in re.finditer(r'"((?:[^"\\]|\\.)*)"|(\S+)', value)]


class SystemdUserUnitManager:
    """Install and control one exact systemd user unit without implicit activation."""

    def __init__(
        self,
        coordinate: DaemonCoordinate,
        *,
        installed_launcher: Path,
        user_units_directory: Optional[Path] = None,
        runner: Optional[SystemctlRunner] = None,
        systemctl_locator: Optional[SystemctlLocator] = None,
        pid_alive: Optional[Callable[[int], bool]] = None,
    ) -> None:
        if not isinstance(coordinate, DaemonCoordinate):
            raise ProtocolRefusal(
                "wake_daemon_coordinate_invalid",
                "systemd user unit requires one coordinate",
            )
        self.coordinate = coordinate
        self.root = coordinate.root
        self.launcher = self._launcher(installed_launcher)
        directory = (
            Path.home() / ".config" / "systemd" / "user"
            if user_units_directory is None
            else Path(user_units_directory)
        )
        if (
            not directory.is_absolute()
            or directory.is_symlink()
            or directory.resolve(strict=False) != directory
        ):
            raise ProtocolRefusal(
                "wake_daemon_user_units_invalid",
                "systemd user units directory must be an absolute nonsymlink path",
            )
        self.user_units_directory = directory
        self.unit_name = f"floati-wake-{coordinate.digest}.service"
        self.unit_path = directory / self.unit_name
        self.label = self.unit_name
        self.plist_path = self.unit_path
        self._injected_runner = runner is not None
        self._runner = _default_runner if runner is None else runner
        self._pid_alive = _default_pid_alive if pid_alive is None else pid_alive
        self._systemctl_locator = (
            _default_systemctl_locator
            if systemctl_locator is None
            else systemctl_locator
        )
        self._systemctl_executable: Optional[str] = None
        self.consent = DaemonConsentLedger(self.root)
        self.lifecycle = DaemonLifecycleLedger(self.root)
        self.daemon_instance_id = "systemd-" + coordinate.digest[:32]

    def digest_mismatch_remedy(self) -> str:
        """Name an action for every wake_daemon_supervisor_digest_mismatch."""

        return SUPERVISOR_DIGEST_MISMATCH_REMEDY.format(
            path=self.unit_path,
            root=self.root.path,
            node=self.coordinate.node_id,
            harness=self.coordinate.harness,
        )

    def preview(self, consent: Optional[Mapping[str, object]] = None) -> Dict[str, object]:
        if consent is None:
            consent = self.consent.require_active(self.coordinate)
        binding = AdapterBindingStore(self.root).read(self.coordinate)
        if (
            binding["adapter_version"] != consent["adapter_version"]
            or binding["adapter_digest"] != consent["adapter_digest"]
        ):
            raise ProtocolRefusal(
                "wake_daemon_adapter_digest_mismatch",
                "systemd user unit consent and adapter binding disagree",
            )
        return self._job_preview(consent, binding)

    def _job_preview(self, consent=None, binding=None) -> Dict[str, object]:
        # The exact installed bytes and consent identify the job. Shutdown
        # never grants execution and does not depend on a live adapter.
        if consent is None:
            consent = self.consent.require_active(self.coordinate)
        if binding is None:
            from .wake_daemon_contract import observed_binding
            binding = observed_binding(self.coordinate)
        logs = self.root.resolve_relative(
            Path("state/wake-daemon/logs") / self.coordinate.digest
        )
        program_arguments = [
            str(self.launcher),
            "wake",
            "daemon",
            "serve",
            "--root",
            str(self.root.path),
            "--as",
            self.coordinate.node_id,
            "--harness",
            self.coordinate.harness,
            "--activation-epoch",
            str(consent["activation_epoch"]),
        ]
        stdout = str(logs.with_suffix(".stdout.log"))
        stderr = str(logs.with_suffix(".stderr.log"))
        encoded = "\n".join(
            (
                "[Unit]",
                f"Description=floati wake daemon {self.coordinate.digest}",
                "",
                "[Service]",
                "Type=simple",
                f"ExecStart={_quote_exec_start(program_arguments)}",
                "Restart=on-failure",
                "RestartSec=10",
                f"StandardOutput=append:{stdout}",
                f"StandardError=append:{stderr}",
                "",
                "[Install]",
                "WantedBy=default.target",
                "",
            )
        ).encode("utf-8")
        return {
            "schema_version": 0,
            "state": "preview",
            "label": self.label,
            "plist_path": str(self.unit_path),
            "plist_digest": hashlib.sha256(encoded).hexdigest(),
            "unit_name": self.unit_name,
            "unit_path": str(self.unit_path),
            "program_arguments": program_arguments,
            "encoded": encoded,
            "consent": consent,
            "binding": binding,
        }

    def install(self) -> Dict[str, object]:
        preview = self.preview()
        encoded = preview["encoded"]
        if not isinstance(encoded, bytes):
            raise ProtocolRefusal(
                "wake_daemon_supervisor_preview_invalid",
                "deterministic systemd user unit bytes are unavailable",
            )
        if self.unit_path.exists() or self.unit_path.is_symlink():
            self._validate_installed(preview)
            created = installed_unit_directories(
                self.root, self.coordinate.node_id, self.coordinate.harness,
                self.unit_path, str(preview["plist_digest"])
            )
        else:
            created = []
            for directory in reversed(list(self.unit_path.parents)[:3]):
                try:
                    directory.mkdir(mode=0o700)
                except FileExistsError:
                    if not directory.is_dir() or directory.is_symlink():
                        raise ProtocolRefusal(
                            "wake_daemon_user_units_invalid",
                            "systemd user unit parent must be an ordinary directory",
                        )
                else:
                    identity = directory.stat()
                    created.append({"path": str(directory), "device": identity.st_dev,
                                    "inode": identity.st_ino})
            log_directory = self.root.resolve_relative("state/wake-daemon/logs")
            log_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = self.unit_path.with_name(
                f".{self.unit_path.name}.{os.getpid()}.{uuid7_hex()}.tmp"
            )
            descriptor = -1
            try:
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                if os.write(descriptor, encoded) != len(encoded):
                    raise OSError("short unit write")
                os.fsync(descriptor)
                os.close(descriptor)
                descriptor = -1
                os.link(temporary, self.unit_path)
                temporary.unlink()
            except OSError as exc:
                if descriptor >= 0:
                    os.close(descriptor)
                temporary.unlink(missing_ok=True)
                remove_created_unit_directories(self.unit_path, created)
                raise ProtocolRefusal(
                    "wake_daemon_supervisor_install_failed",
                    "systemd user unit could not be installed",
                ) from exc
            self._validate_installed(preview)
        receipt = self._record(
            preview,
            event="installed",
            state="installed",
            reason_code=None,
        )
        try:
            self.lifecycle.record_directory_ownership(
                self.coordinate,
                lifecycle_receipt_id=str(receipt["id"]),
                unit_path=str(self.unit_path),
                unit_digest=str(preview["plist_digest"]),
                created_directories=created,
                idempotency_key="systemd-directories-" + str(receipt["id"]),
            )
        except (OSError, DurabilityFailure):
            # The unit is installed. Without the optional second append,
            # removal preserves every parent, just as for a legacy install.
            pass
        return self._artifact(preview, "installed", None, receipt)

    def start(self) -> Dict[str, object]:
        preview = start_preview(self)
        self._validate_installed(preview)
        executable = self._resolve_systemctl_executable()
        reload = self._systemctl((executable, "--user", "daemon-reload"))
        if reload.returncode != 0:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_start_failed",
                "systemctl daemon-reload refused the exact user unit",
            )
        started = self._systemctl(
            (executable, "--user", "start", self.unit_name)
        )
        if started.returncode != 0:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_start_failed",
                "systemctl start refused the exact user unit",
            )
        receipt = self._record(
            preview, event="started", state="running", reason_code=None
        )
        return self._artifact(preview, "running", None, receipt)

    def status(self) -> Dict[str, object]:
        preview = self._job_preview()
        self._validate_installed(preview)
        observed = self.observe()
        if observed == "running":
            return self._artifact(preview, "running", None, None)
        if observed == "stopped":
            return self._artifact(
                preview, "stopped", "wake_daemon_process_absent", None
            )
        return self._artifact(
            preview, "unknown", "wake_daemon_process_unknown", None
        )

    def observe(self) -> str:
        """Ask systemd about the unit by its name alone."""
        observed = self._systemctl(
            (self._resolve_systemctl_executable(), "--user", "is-active", self.unit_name)
        )
        if observed.returncode == 0:
            return "running"
        return "stopped" if systemd_says_stopped(observed) else "unknown"

    def stop(self, preview: Optional[Mapping[str, object]] = None) -> Dict[str, object]:
        # WD-2 (d): the launchd twin's contract - the stop verb proves its
        # work or names exactly what it saw (`stop_unproven`), never
        # `unknown` under a clean exit; a stop of a daemon that is not
        # running says so by name.
        if preview is None:
            preview = self._job_preview()
        self._validate_installed(preview)
        executable = self._resolve_systemctl_executable()

        def run(*words: str) -> Optional[subprocess.CompletedProcess[str]]:
            try:
                return self._systemctl((executable, "--user", *words, self.unit_name))
            except ProtocolRefusal as exc:
                if exc.code != "wake_daemon_systemctl_unavailable":
                    raise
                return None  # It did not run or did not answer in time, which proves nothing.

        stop = prove_systemd_stop(
            lambda: run("is-active"),
            lambda: run("show", "-p", "MainPID", "--value"),
            lambda: run("stop"),
            self._pid_alive,
        )
        if stop.absent:
            receipt = self._record(
                preview,
                event="stopped",
                state="stopped",
                reason_code="wake_daemon_process_absent",
            )
            return self._artifact(
                preview,
                "stopped",
                "wake_daemon_process_absent",
                receipt,
                observation={"is_active_returncode": stop.first},
            )
        observed_pid = stop.seen[0] if stop.seen else None
        observation = {
            "observed_pid": observed_pid,
            "is_active_returncode": stop.last,
            "post_observed_pid": stop.last_pid,
            "pid_alive": bool(stop.alive) if stop.seen else None,
        }
        if not stop.proven:
            state = "stop_unproven"
            reason: Optional[str] = "wake_daemon_stop_unproven"
            receipt = self._record(
                preview, event="owner_unknown", state="unknown", reason_code=reason
            )
        else:
            state = "stopped"
            reason = None if observed_pid is not None else "wake_daemon_process_absent"
            receipt = self._record(
                preview, event="stopped", state="stopped", reason_code=reason
            )
        return self._artifact(preview, state, reason, receipt, observation=observation)

    def remove(self, *, expected_plist_digest: Optional[str] = None) -> Dict[str, object]:
        preview = self._job_preview()
        expected = (
            str(preview["plist_digest"])
            if expected_plist_digest is None
            else expected_plist_digest
        )
        if expected != preview["plist_digest"]:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "requested removal digest differs from the deterministic unit",
                remedy=self.digest_mismatch_remedy(),
            )
        # Without the file no Floati command can stop the job any more, so the stop comes first and must be proven.
        stopped = stop_for_removal(self, preview)
        if stopped["state"] != "stopped":
            return keep_unproven(stopped, stopped, self.coordinate, verb="remove")
        return self._remove_preview(preview, expected)

    def revoke(self, *, idempotency_key: str) -> Dict[str, object]:
        consent = revocable_consent(self.consent, self.coordinate, self.unit_path)
        withdrawn = consent["state"] == "revoked"
        # Preserve the existing unbound case. Contents never authorize shutdown.
        binding = AdapterBindingStore(self.root).path(self.coordinate)
        if binding.is_symlink() or not binding.is_file():
            reason = (
                "wake_daemon_unbound_plist_preserved"
                if self.unit_path.exists() or self.unit_path.is_symlink()
                else None
            )
            revoked = consent if withdrawn else self.consent.revoke(
                self.coordinate, idempotency_key=idempotency_key
            )
            prior = self._last_lifecycle()
            receipt = self.lifecycle.record(
                self.coordinate,
                daemon_instance_id=self.daemon_instance_id,
                activation_epoch=int(consent["activation_epoch"]),
                event="revoked",
                state="revoked",
                reason_code=reason,
                adapter_digest=str(consent["adapter_digest"]),
                plist_digest=None,
                session_digest=None,
                predecessor_receipt_id=None if prior is None else str(prior["id"]),
                idempotency_key="systemd-revoked-" + uuid7_hex(),
            )
            return {
                "schema_version": 0,
                "state": "revoked",
                "reason_code": reason,
                "label": self.label,
                "plist_path": str(self.unit_path),
                "plist_digest": None,
                "receipt": receipt,
                "consent_receipt": revoked,
            }
        preview = self._job_preview(consent)
        process_state = "unknown"
        process_reason: Optional[str] = "wake_daemon_process_unknown"
        stopped = None
        if self.unit_path.exists() or self.unit_path.is_symlink():
            stopped = self.stop(preview)
            process_state = str(stopped["state"])
            process_reason = stopped["reason_code"]
            if process_state == "stopped":
                self._remove_preview(preview, str(preview["plist_digest"]))
        if not withdrawn:
            self.consent.revoke(self.coordinate, idempotency_key=idempotency_key)
        final_state = "revoked" if process_state == "stopped" else "unknown"
        receipt = self._record(
            preview,
            event="revoked",
            state=final_state,
            reason_code=None if final_state == "revoked" else process_reason,
        )
        artifact = self._artifact(
            preview,
            final_state,
            None if final_state == "revoked" else process_reason,
            receipt,
        )
        if stopped is None or process_state == "stopped":
            return artifact
        # The file is what a later stop, revoke or uninstall finds the job by.
        return keep_unproven(artifact, stopped, self.coordinate)

    def _remove_preview(
        self, preview: Mapping[str, object], expected_digest: str
    ) -> Dict[str, object]:
        encoded, identity = self._read_installed()
        if hashlib.sha256(encoded).hexdigest() != expected_digest:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "installed systemd user unit differs from the expected digest",
                remedy=self.digest_mismatch_remedy(),
            )
        created = installed_unit_directories(
            self.root, self.coordinate.node_id, self.coordinate.harness, self.unit_path, expected_digest
        )
        quarantine = self.unit_path.with_name(
            f".{self.unit_path.name}.{uuid7_hex()}.remove"
        )
        try:
            os.replace(self.unit_path, quarantine)
            moved = os.lstat(quarantine)
            if (moved.st_dev, moved.st_ino) != identity:
                raise OSError("unit identity changed before quarantine")
            if hashlib.sha256(quarantine.read_bytes()).hexdigest() != expected_digest:
                raise OSError("unit digest changed in quarantine")
            quarantine.unlink()
        except OSError as exc:
            if quarantine.exists() and not self.unit_path.exists():
                try:
                    os.replace(quarantine, self.unit_path)
                except OSError:
                    pass
            raise ProtocolRefusal(
                "wake_daemon_supervisor_remove_failed",
                "exact systemd user unit could not be safely removed",
            ) from exc
        remove_created_unit_directories(self.unit_path, created)
        receipt = self._record(
            preview, event="removed", state="removed", reason_code=None
        )
        return self._artifact(preview, "removed", None, receipt)

    def _validate_installed(self, preview: Mapping[str, object]) -> None:
        if not self.unit_path.exists() and not self.unit_path.is_symlink():
            raise ProtocolRefusal(
                "wake_daemon_supervisor_missing",
                "the exact systemd user unit is not installed",
            )
        encoded, _identity = self._read_installed()
        if (
            encoded != preview["encoded"]
            or hashlib.sha256(encoded).hexdigest() != preview["plist_digest"]
        ):
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "installed systemd user unit does not match the deterministic preview",
                remedy=self.digest_mismatch_remedy(),
            )

    def _read_installed(self) -> tuple[bytes, tuple[int, int]]:
        if self.unit_path.is_symlink() or not self.unit_path.is_file():
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "systemd user unit is absent, symlinked, or not a regular file",
                remedy=self.digest_mismatch_remedy(),
            )
        descriptor = -1
        try:
            descriptor = os.open(
                self.unit_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            )
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise OSError("not regular")
            encoded = os.read(descriptor, 65537)
            if len(encoded) > 65536:
                raise OSError("oversized")
        except OSError as exc:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "systemd user unit could not be read exactly",
                remedy=self.digest_mismatch_remedy(),
            ) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return encoded, (info.st_dev, info.st_ino)

    def _systemctl(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        executable = self._resolve_systemctl_executable()
        unit = self.unit_name
        valid = (
            argv == (executable, "--user", "daemon-reload")
            or argv == (executable, "--user", "start", unit)
            or argv == (executable, "--user", "stop", unit)
            or argv == (executable, "--user", "is-active", unit)
            or argv
            == (executable, "--user", "show", "-p", "MainPID", "--value", unit)
        )
        if not valid:
            raise ProtocolRefusal(
                "wake_daemon_systemctl_vector_invalid",
                "systemctl invocation is outside the fixed user-unit surface",
            )
        try:
            return self._runner(argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProtocolRefusal(
                "wake_daemon_systemctl_unavailable", "systemctl result is unknown"
            ) from exc

    def _resolve_systemctl_executable(self) -> str:
        if not self._injected_runner and not sys.platform.startswith("linux"):
            raise ProtocolRefusal(
                "wake_daemon_systemd_unmeasurable",
                "systemd user units are not measurable on this platform",
            )
        if self._systemctl_executable is not None:
            return self._systemctl_executable
        try:
            candidate = self._systemctl_locator()
        except OSError as exc:
            raise ProtocolRefusal(
                "wake_daemon_systemctl_unavailable",
                "systemctl executable could not be resolved from PATH",
            ) from exc
        if candidate is None:
            detail = (
                "systemctl executable is absent from fixed candidates: "
                + ", ".join(SYSTEMCTL_CANDIDATES)
                if self._systemctl_locator is _default_systemctl_locator
                else "operator-declared systemctl executable is absent"
            )
            raise ProtocolRefusal(
                "wake_daemon_systemctl_unavailable",
                detail,
            )
        path = Path(candidate).expanduser()
        try:
            if not path.is_absolute():
                raise OSError("systemctl path is not absolute")
            resolved = path.resolve(strict=True)
            metadata = resolved.stat()
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o111 == 0:
                raise OSError("systemctl path is not an ordinary executable")
        except (OSError, RuntimeError) as exc:
            raise ProtocolRefusal(
                "wake_daemon_systemctl_unavailable",
                "resolved systemctl path is not an absolute ordinary executable",
            ) from exc
        self._systemctl_executable = str(resolved)
        return self._systemctl_executable

    def _record(
        self,
        preview: Mapping[str, object],
        *,
        event: str,
        state: str,
        reason_code: Optional[str],
    ) -> Dict[str, object]:
        binding = preview["binding"]
        consent = preview["consent"]
        if not isinstance(consent, dict) or (
            binding is None and event in {"installed", "started"}
        ):
            raise ProtocolRefusal(
                "wake_daemon_supervisor_preview_invalid",
                "systemd user unit preview lacks binding or consent testimony",
            )
        prior = self._last_lifecycle()
        return self.lifecycle.record(
            self.coordinate,
            daemon_instance_id=self.daemon_instance_id,
            activation_epoch=int(consent["activation_epoch"]),
            event=event,
            state=state,
            reason_code=reason_code,
            adapter_digest=str(consent["adapter_digest"]),
            plist_digest=str(preview["plist_digest"]),
            session_digest=None if binding is None else str(binding["session_digest"]),
            predecessor_receipt_id=None if prior is None else str(prior["id"]),
            idempotency_key=f"systemd-{event}-{uuid7_hex()}",
        )

    def _last_lifecycle(self) -> Optional[Dict[str, object]]:
        rows = read_records_snapshot(
            self.root,
            Path("receipts/wake-daemon") / f"{self.coordinate.node_id}.jsonl",
            allowed_kinds=DAEMON_KINDS,
        )
        matching = [
            row
            for row in rows
            if row.get("kind") == "wake_daemon_lifecycle_receipt"
            and row.get("coordinate_digest") == self.coordinate.digest
        ]
        return None if not matching else matching[-1]

    @staticmethod
    def _artifact(
        preview: Mapping[str, object],
        state: str,
        reason_code: Optional[str],
        receipt: Optional[Mapping[str, object]],
        observation: Optional[Mapping[str, object]] = None,
    ) -> Dict[str, object]:
        artifact = {
            "schema_version": 0,
            "state": state,
            "reason_code": reason_code,
            "label": preview["label"],
            "plist_path": preview["plist_path"],
            "plist_digest": preview["plist_digest"],
            "receipt": None if receipt is None else dict(receipt),
        }
        if observation is not None:
            artifact["observation"] = dict(observation)
        return artifact

    @staticmethod
    def _launcher(value: Path) -> Path:
        path = Path(value).expanduser()
        if (
            not path.is_absolute()
            or path.is_symlink()
            or not path.is_file()
            or path.stat().st_mode & 0o111 == 0
        ):
            raise ProtocolRefusal(
                "wake_daemon_launcher_invalid",
                "installed launcher must be an absolute ordinary executable",
            )
        return path.resolve(strict=True)
