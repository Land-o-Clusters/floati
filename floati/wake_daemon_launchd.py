"""Digest-bound macOS user LaunchAgent lifecycle for one wake daemon."""

from __future__ import annotations

import hashlib
import os
import plistlib
import shlex
import stat
import subprocess
import time
from pathlib import Path
from typing import Callable, Dict, Mapping, NamedTuple, Optional

from .errors import ProtocolRefusal
from .ids import uuid7_hex
from .jsonl import read_records_snapshot
from .wake_daemon_contract import (
    DAEMON_KINDS,
    AdapterBindingStore,
    DaemonConsentLedger,
    DaemonCoordinate,
    DaemonLifecycleLedger,
)


LaunchctlRunner = Callable[[tuple[str, ...]], subprocess.CompletedProcess[str]]

# AGENTS.md: every refusal names a remedy, and this one shipped with none - a
# reader got "installed LaunchAgent plist does not match the deterministic
# preview" and no action. The cause is almost never drift: the plist's
# ProgramArguments[0] is the ABSOLUTE PATH of the executable that installed it,
# so invoking from a different checkout composes a different plist and a
# different digest. That is a measured incident (MX1-M14), not a hypothesis -
# the reporter nearly filed it as a defect, then re-ran from the installing
# executable and the installed plist's sha256 was byte-identical to the digest
# recorded at install.
#
# The remedy names the plist path itself because the verbs that would print it
# - status, stop, remove - ALL validate first and refuse with this same code.
# Sending the reader to a verb that refuses is not a remedy.
SUPERVISOR_DIGEST_MISMATCH_REMEDY = (
    "the installed LaunchAgent names the absolute path of the executable that "
    "installed it: read ProgramArguments[0] in {path} and run this verb from "
    "that checkout, or install the one you want with 'floati wake daemon "
    "install --root {root} --as {node} --harness {harness}'"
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


def _launchctl_print_pid(stdout: str) -> Optional[int]:
    """The job's own process number as macOS prints it: one tab, `pid = <n>`."""

    import re

    # Exactly one tab: the job's own facts are one level in, everything nested is deeper.
    found = re.search(r"^\tpid = (\d+)$", stdout, re.MULTILINE)
    return None if found is None else int(found.group(1))


# macOS keeps a job listed until its process has ended, so one question right after `bootout` can
# come too early. Measured on macOS 26.6.2: a listener stays listed 0.6 to 1.1 s, and launchd kills a
# job that will not end after 5.1 s. Past this limit the stop is unproven, as it was before.
STOP_PROOF_SECONDS = 10.0


def wait_for_stop_proof(proven: Callable[[], bool]) -> bool:
    """Ask until `proven` answers yes or the limit passes."""

    deadline = time.monotonic() + STOP_PROOF_SECONDS
    while True:
        if proven():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


class StopProof(NamedTuple):
    """What one stop of a job saw. An exit code of None means the question could not run."""

    proven: bool
    first: Optional[int]
    last: Optional[int]
    last_pid: Optional[int]
    seen: tuple  # Every process number any answer named, in order.
    alive: tuple  # Those of them that still run.
    absent: bool  # The first answer already said that no such job runs.


def prove_launchd_stop(ask, bootout, pid_alive) -> StopProof:
    """Stop one launchd job and prove it, for every caller that stops one.

    `ask` runs `launchctl print` and gives its result, or None; `bootout` asks launchd to stop the job. Only exit
    113 says the job is gone: any other failure says nothing. Every process seen from the first question to the
    last must be gone as well.
    """
    seen: list = []

    def question():
        answer = ask()
        code = None if answer is None else answer.returncode
        pid = _launchctl_print_pid(str(answer.stdout)) if code == 0 else None
        if pid is not None and pid not in seen:
            seen.append(pid)
        return code, pid

    first, last_pid = question()
    last = first
    if first != 113:
        bootout()

        def gone() -> bool:
            nonlocal last, last_pid
            last, last_pid = question()
            return last == 113

        wait_for_stop_proof(gone)
    alive = tuple(pid for pid in seen if pid_alive(pid))
    return StopProof(last == 113 and not alive, first, last, last_pid, tuple(seen), alive, first == 113)


def start_preview(manager):
    """Only an explicit start of an owned job can attempt Codex repair."""
    try:
        return manager.preview()
    except ProtocolRefusal as exc:
        if manager.coordinate.harness != "codex" or exc.code != "wake_daemon_executable_invalid":
            raise
    from .codex_binding_repair import repair_codex_binding

    manager._validate_installed(manager._job_preview())
    repair_codex_binding(manager.coordinate)
    return manager.preview()


def revocable_consent(ledger, coordinate, job_file: Path) -> Dict[str, object]:
    """The consent a revoke works on: the active one, or the withdrawn one whose job file is still here.

    A revoke that could not prove the stop leaves the file, so the same command finishes it later.
    """
    try:
        return ledger.require_active(coordinate)
    except ProtocolRefusal as exc:
        last = ledger.last(coordinate)
        if (exc.code != "wake_daemon_consent_absent" or last is None or last.get("state") != "revoked"
                or not os.path.lexists(job_file)):
            raise
        return last


def daemon_command(verb: str, coordinate) -> str:
    return shlex.join(["floati", "wake", "daemon", verb, "--root", str(coordinate.root.path),
                       "--as", coordinate.node_id, "--harness", coordinate.harness])


def keep_unproven(artifact: Dict[str, object], stopped: Mapping[str, object], coordinate,
                  verb: str = "revoke") -> Dict[str, object]:
    """Say that a revoke or a remove kept the job's file, what the stop saw, and the command that finishes it."""
    return {**artifact, "observation": stopped["observation"], "job_file_kept": True,
            "remedy": daemon_command(verb, coordinate)}


def stop_for_removal(manager, preview: Mapping[str, object]) -> Dict[str, object]:
    """The proof of `stop`. A service manager that does not run or answer leaves the stop unproven."""
    try:
        return manager.stop(preview)
    except ProtocolRefusal as exc:
        if exc.code not in {"wake_daemon_launchctl_unavailable", "wake_daemon_systemctl_unavailable"}:
            raise
        return manager._artifact(preview, "stop_unproven", exc.code, None, observation={"answered": False})


def observe_without_consent(manager) -> Optional[str]:
    """What the service manager says of a job whose consent is withdrawn: running, stopped or unknown.

    None where no job can be left: nothing was ever installed here, or a revoke proved the stop and took the file.
    """
    last = manager._last_lifecycle()
    if not os.path.lexists(manager.plist_path) and (last is None or last["state"] == "revoked"):
        return None
    try:
        return manager.observe()
    except ProtocolRefusal:
        return "unknown"  # No answer says nothing about the job.


class LaunchAgentManager:
    """Install and control one exact user-domain plist without implicit activation."""

    def __init__(
        self,
        coordinate: DaemonCoordinate,
        *,
        installed_launcher: Path,
        launch_agents_directory: Optional[Path] = None,
        uid: Optional[int] = None,
        runner: Optional[LaunchctlRunner] = None,
        pid_alive: Optional[Callable[[int], bool]] = None,
    ) -> None:
        if not isinstance(coordinate, DaemonCoordinate):
            raise ProtocolRefusal(
                "wake_daemon_coordinate_invalid", "LaunchAgent requires one coordinate"
            )
        self.coordinate = coordinate
        self.root = coordinate.root
        self.launcher = self._launcher(installed_launcher)
        directory = (
            Path.home() / "Library" / "LaunchAgents"
            if launch_agents_directory is None
            else Path(launch_agents_directory)
        )
        if (
            not directory.is_absolute()
            or directory.is_symlink()
            or directory.resolve(strict=False) != directory
        ):
            raise ProtocolRefusal(
                "wake_daemon_launch_agents_invalid",
                "LaunchAgents directory must be an absolute nonsymlink path",
            )
        self.launch_agents_directory = directory
        selected_uid = os.getuid() if uid is None else uid
        if (
            not isinstance(selected_uid, int)
            or isinstance(selected_uid, bool)
            or selected_uid < 0
        ):
            raise ProtocolRefusal(
                "wake_daemon_uid_invalid", "LaunchAgent uid is invalid"
            )
        self.uid = selected_uid
        self.label = "com.landoclusters.floati.wake." + coordinate.digest
        self.plist_path = directory / f"{self.label}.plist"
        self._runner = _default_runner if runner is None else runner
        self._pid_alive = _default_pid_alive if pid_alive is None else pid_alive
        self.consent = DaemonConsentLedger(self.root)
        self.lifecycle = DaemonLifecycleLedger(self.root)
        self.daemon_instance_id = "launchd-" + coordinate.digest[:32]

    def digest_mismatch_remedy(self) -> str:
        """Name an action for every wake_daemon_supervisor_digest_mismatch."""

        return SUPERVISOR_DIGEST_MISMATCH_REMEDY.format(
            path=self.plist_path,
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
                "LaunchAgent consent and adapter binding disagree",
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
        plist: Dict[str, object] = {
            "Label": self.label,
            "ProgramArguments": [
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
            ],
            "RunAtLoad": False,
            "KeepAlive": {"SuccessfulExit": False},
            "ProcessType": "Background",
            "ThrottleInterval": 10,
            "StandardOutPath": str(logs.with_suffix(".stdout.log")),
            "StandardErrorPath": str(logs.with_suffix(".stderr.log")),
        }
        encoded = plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=True)
        return {
            "schema_version": 0,
            "state": "preview",
            "label": self.label,
            "plist_path": str(self.plist_path),
            "plist": plist,
            "encoded": encoded,
            "plist_digest": hashlib.sha256(encoded).hexdigest(),
            "consent": consent,
            "binding": binding,
        }

    def install(self) -> Dict[str, object]:
        preview = self.preview()
        encoded = preview["encoded"]
        if not isinstance(encoded, bytes):
            raise ProtocolRefusal(
                "wake_daemon_supervisor_preview_invalid",
                "deterministic LaunchAgent bytes are unavailable",
            )
        if self.plist_path.exists() or self.plist_path.is_symlink():
            self._validate_installed(preview)
        else:
            self.launch_agents_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            log_directory = self.root.resolve_relative("state/wake-daemon/logs")
            log_directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = self.plist_path.with_name(
                f".{self.plist_path.name}.{os.getpid()}.{uuid7_hex()}.tmp"
            )
            descriptor = -1
            try:
                descriptor = os.open(
                    temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
                if os.write(descriptor, encoded) != len(encoded):
                    raise OSError("short plist write")
                os.fsync(descriptor)
                os.close(descriptor)
                descriptor = -1
                os.link(temporary, self.plist_path)
                temporary.unlink()
            except OSError as exc:
                if descriptor >= 0:
                    os.close(descriptor)
                temporary.unlink(missing_ok=True)
                raise ProtocolRefusal(
                    "wake_daemon_supervisor_install_failed",
                    "LaunchAgent plist could not be installed",
                ) from exc
            self._validate_installed(preview)
        receipt = self._record(
            preview,
            event="installed",
            state="installed",
            reason_code=None,
        )
        return self._artifact(preview, "installed", None, receipt)

    def start(self) -> Dict[str, object]:
        preview = start_preview(self)
        self._validate_installed(preview)
        loaded = self._launchctl(("/bin/launchctl", "print", f"{self.domain}/{self.label}"))
        if loaded.returncode == 113:
            bootstrap = self._launchctl(
                ("/bin/launchctl", "bootstrap", self.domain, str(self.plist_path))
            )
            if bootstrap.returncode != 0:
                raise ProtocolRefusal(
                    "wake_daemon_supervisor_start_failed",
                    "launchctl bootstrap refused the exact user LaunchAgent",
                )
        elif loaded.returncode != 0:
            # OPUS-RULED 2026-12-26
            raise ProtocolRefusal(
                "wake_daemon_supervisor_start_failed",
                "launchctl could not determine whether this job is loaded",
            )
        kickstart = self._launchctl(
            ("/bin/launchctl", "kickstart", f"{self.domain}/{self.label}")
        )
        if kickstart.returncode != 0:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_start_failed",
                "launchctl kickstart refused the exact user LaunchAgent",
            )
        receipt = self._record(
            preview, event="started", state="running", reason_code=None
        )
        return self._artifact(preview, "running", None, receipt)

    def status(self) -> Dict[str, object]:
        preview = self._job_preview()
        self._validate_installed(preview)
        observed = self.observe(loaded="stopped")
        if observed == "running":
            return self._artifact(preview, "running", None, None)
        if observed == "stopped":
            return self._artifact(
                preview, "stopped", "wake_daemon_process_absent", None
            )
        return self._artifact(
            preview, "unknown", "wake_daemon_process_unknown", None
        )

    def observe(self, loaded: str = "unknown") -> str:
        """Ask launchd about the job by its label alone.

        `loaded` is the word for a job that launchd lists without a process, between restarts for example.
        """
        observed = self._launchctl(
            ("/bin/launchctl", "print", f"{self.domain}/{self.label}")
        )
        if observed.returncode == 0:
            return loaded if _launchctl_print_pid(str(observed.stdout)) is None else "running"
        return "stopped" if observed.returncode == 113 else "unknown"

    def stop(self, preview: Optional[Mapping[str, object]] = None) -> Dict[str, object]:
        # WD-2 (d): a stop verb proves its work. The 2026-09-10 dispatch
        # measured this verb reporting `unknown` under `ok` for four daemons,
        # two of which it had just stopped and two of which were still
        # running - return-code conventions cannot tell those apart, an
        # observed pid can. The contract: `stopped` with the observed pid
        # gone, `stop_unproven` naming exactly what it saw, never `unknown`
        # under a clean exit; and a stop of a daemon that is not running
        # says so by name.
        if preview is None:
            preview = self._job_preview()
        self._validate_installed(preview)
        target = f"{self.domain}/{self.label}"
        stop = prove_launchd_stop(
            lambda: self._launchctl(("/bin/launchctl", "print", target)),
            lambda: self._launchctl(("/bin/launchctl", "bootout", target)),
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
                observation={"print_returncode": stop.first},
            )
        observed_pid = stop.seen[0] if stop.seen else None
        observation = {
            "observed_pid": observed_pid,
            "post_print_returncode": stop.last,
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
                "requested removal digest differs from the deterministic plist",
                remedy=self.digest_mismatch_remedy(),
            )
        # Without the file no Floati command can stop the job any more, so the stop comes first and must be proven.
        stopped = stop_for_removal(self, preview)
        if stopped["state"] != "stopped":
            return keep_unproven(stopped, stopped, self.coordinate, verb="remove")
        return self._remove_preview(preview, expected)

    def revoke(self, *, idempotency_key: str) -> Dict[str, object]:
        consent = revocable_consent(self.consent, self.coordinate, self.plist_path)
        withdrawn = consent["state"] == "revoked"
        # Preserve the existing unbound case. Contents never authorize shutdown.
        binding = AdapterBindingStore(self.root).path(self.coordinate)
        if binding.is_symlink() or not binding.is_file():
            reason = (
                "wake_daemon_unbound_plist_preserved"
                if self.plist_path.exists() or self.plist_path.is_symlink()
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
                idempotency_key="launchd-revoked-" + uuid7_hex(),
            )
            return {
                "schema_version": 0,
                "state": "revoked",
                "reason_code": reason,
                "label": self.label,
                "plist_path": str(self.plist_path),
                "plist_digest": None,
                "receipt": receipt,
                "consent_receipt": revoked,
            }
        preview = self._job_preview(consent)
        process_state = "unknown"
        process_reason: Optional[str] = "wake_daemon_process_unknown"
        stopped = None
        if self.plist_path.exists() or self.plist_path.is_symlink():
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

    @property
    def domain(self) -> str:
        return f"gui/{self.uid}"

    def _remove_preview(
        self, preview: Mapping[str, object], expected_digest: str
    ) -> Dict[str, object]:
        encoded, identity = self._read_installed()
        if hashlib.sha256(encoded).hexdigest() != expected_digest:
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "installed LaunchAgent plist differs from the expected digest",
                remedy=self.digest_mismatch_remedy(),
            )
        quarantine = self.plist_path.with_name(
            f".{self.plist_path.name}.{uuid7_hex()}.remove"
        )
        try:
            os.replace(self.plist_path, quarantine)
            moved = os.lstat(quarantine)
            if (moved.st_dev, moved.st_ino) != identity:
                raise OSError("plist identity changed before quarantine")
            if hashlib.sha256(quarantine.read_bytes()).hexdigest() != expected_digest:
                raise OSError("plist digest changed in quarantine")
            quarantine.unlink()
        except OSError as exc:
            if quarantine.exists() and not self.plist_path.exists():
                try:
                    os.replace(quarantine, self.plist_path)
                except OSError:
                    pass
            raise ProtocolRefusal(
                "wake_daemon_supervisor_remove_failed",
                "exact LaunchAgent plist could not be safely removed",
            ) from exc
        receipt = self._record(
            preview, event="removed", state="removed", reason_code=None
        )
        return self._artifact(preview, "removed", None, receipt)

    def _validate_installed(self, preview: Mapping[str, object]) -> None:
        if not self.plist_path.exists() and not self.plist_path.is_symlink():
            raise ProtocolRefusal(
                "wake_daemon_supervisor_missing",
                "the exact user LaunchAgent plist is not installed",
            )
        encoded, _identity = self._read_installed()
        if (
            encoded != preview["encoded"]
            or hashlib.sha256(encoded).hexdigest() != preview["plist_digest"]
        ):
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "installed LaunchAgent plist does not match the deterministic preview",
                remedy=self.digest_mismatch_remedy(),
            )

    def _read_installed(self) -> tuple[bytes, tuple[int, int]]:
        if self.plist_path.is_symlink() or not self.plist_path.is_file():
            raise ProtocolRefusal(
                "wake_daemon_supervisor_digest_mismatch",
                "LaunchAgent plist is absent, symlinked, or not a regular file",
                remedy=self.digest_mismatch_remedy(),
            )
        descriptor = -1
        try:
            descriptor = os.open(
                self.plist_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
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
                "LaunchAgent plist could not be read exactly",
                remedy=self.digest_mismatch_remedy(),
            ) from exc
        finally:
            if descriptor >= 0:
                os.close(descriptor)
        return encoded, (info.st_dev, info.st_ino)

    def _launchctl(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        target = f"{self.domain}/{self.label}"
        valid = (
            argv == ("/bin/launchctl", "bootstrap", self.domain, str(self.plist_path))
            or argv == ("/bin/launchctl", "kickstart", target)
            or argv == ("/bin/launchctl", "bootout", target)
            or argv == ("/bin/launchctl", "print", target)
        )
        if not valid:
            raise ProtocolRefusal(
                "wake_daemon_launchctl_vector_invalid",
                "launchctl invocation is outside the fixed user-domain surface",
            )
        try:
            return self._runner(argv)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProtocolRefusal(
                "wake_daemon_launchctl_unavailable", "launchctl result is unknown"
            ) from exc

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
                "LaunchAgent preview lacks binding or consent testimony",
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
            idempotency_key=f"launchd-{event}-{uuid7_hex()}",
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
