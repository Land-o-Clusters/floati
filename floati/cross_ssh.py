"""Construct an SSH command solely from the local operator's selection."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from ipaddress import IPv6Address
import os
import re
import select
import signal
import socket
import subprocess
import threading
from time import monotonic

from .errors import ProtocolRefusal


_SSH_EXECUTABLE = "/usr/bin/ssh"
UNQUALIFIED = "The selected SSH client and mode have not been qualified."


def _invalid():
    return ProtocolRefusal("cross_ssh_input_invalid", "Choose a valid SSH destination and absolute launcher path.")


def _matches(value, pattern):
    return type(value) is str and re.fullmatch(pattern, value, re.ASCII) is not None


def valid_host(host):
    if type(host) is not str or not 1 <= len(host) <= 253:
        return False
    if host.startswith("[") and host.endswith("]") and _matches(host[1:-1], r"[0-9a-fA-F:.]+"):
        try:
            IPv6Address(host[1:-1])
        except ValueError:
            return False
        return True
    return all(_matches(label, r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?") for label in host.split("."))


@dataclass(frozen=True, repr=False)
class SshTarget:
    user: str
    host: str
    port: int
    launcher: str
    alias: str | None = None

    def __post_init__(self):
        if (not _matches(self.user, r"[a-z_][a-z0-9_-]{0,31}") or not valid_host(self.host)
            or type(self.port) is not int or not 1 <= self.port <= 65535
            or (self.alias is not None and not _matches(self.alias, r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"))
            or type(self.launcher) is not str or len(self.launcher) > 255 or not self.launcher.startswith("/")
            or any(part in {".", ".."} or not _matches(part, r"[A-Za-z0-9._-]{1,64}")
                   for part in self.launcher.split("/")[1:])):
            raise _invalid()

    def argv(self, *, bootstrap: bool):
        return [_SSH_EXECUTABLE, *self.arguments(bootstrap=bootstrap)]

    def arguments(self, *, bootstrap: bool):
        """One remote command string, consisting of shell-safe words only."""
        if type(bootstrap) is not bool:
            raise _invalid()
        command = "cross pair relay" if bootstrap else "cross endpoint --stdio"
        argv = []
        if self.alias is None:
            argv.extend(("-F", "none"))
        argv.extend(("-T", "-e", "none"))
        for option in (
            "BatchMode=yes", "RequestTTY=no", "ForwardAgent=no", "ForwardX11=no",
            "ClearAllForwardings=yes", "ControlMaster=no", "ControlPath=none",
            "PermitLocalCommand=no", "StrictHostKeyChecking=yes", "UpdateHostKeys=no",
            "CheckHostIP=no", "ConnectTimeout=10", "ServerAliveInterval=15", "ServerAliveCountMax=2",
        ):
            argv.extend(("-o", option))
        if self.alias is None:
            argv.extend(("-p", str(self.port), "-l", self.user))
        argv.extend(("--", self.alias or self.host, f"{self.launcher} {command}"))
        return argv


# The protocol socket is independent of the continuously drained diagnostic pipe.
# Keep a small suffix so an OpenSSH category split across reads still matches.
_CATEGORIES = {
    b"host key verification failed": "host_key_verification_failed",
    b"remote host identification has changed": "host_key_verification_failed",
    b"permission denied": "permission_denied",
    b"connection refused": "connection_refused",
    b"connection timed out": "connection_timed_out",
    b"could not resolve hostname": "could_not_resolve",
}

# A refusal that the other machine's own program leaves on its stderr (`cross_optin._run_ssh_endpoint`) and that has words here
# too. It counts only as a complete line with exactly this code and nothing else. The code only chooses one of this machine's
# own sentences. No journal row holds it.
PEER_REASONS = ("cross_endpoints_unproven",)
_REASON_LINE = 1 + max(map(len, PEER_REASONS))


class SshProcess:
    """Owned protocol stream. The local transport owner supplies a qualified executable."""

    def __init__(self, target, *, bootstrap):
        if type(target) is not SshTarget:
            raise _invalid()
        argv = [_SSH_EXECUTABLE, *target.arguments(bootstrap=bootstrap)]
        self.stream, child_stream = socket.socketpair()
        self._closed = False
        self._cleanup_failed = False
        self._lifecycle = threading.RLock()
        self._drained = threading.Event()
        self._stop = threading.Event()
        self._classification = "other"
        self.peer_reason = None
        # Do not pass provider credentials, askpass programs, loader settings or display handles.
        environment = {k: os.environ[k] for k in ("HOME", "SSH_AUTH_SOCK") if k in os.environ}
        environment.update(PATH="/usr/bin:/bin", LC_ALL="C", SSH_ASKPASS_REQUIRE="never")
        try:
            self._child = subprocess.Popen(argv, stdin=child_stream, stdout=child_stream, stderr=subprocess.PIPE,
                                           start_new_session=True, close_fds=True, cwd="/", env=environment)
        except OSError:
            self.stream.close()
            raise ProtocolRefusal("cross_transport_ssh_failed", "SSH could not start.") from None
        finally:
            child_stream.close()
        self._thread = threading.Thread(target=self._drain, name="floati-ssh-diagnostics", daemon=True)
        try:
            self._thread.start()
        except BaseException:
            self.stream.close()
            self._signal_group(signal.SIGKILL)
            self._child.wait()
            self._child.stderr.close()
            raise

    def _signal_group(self, sig):
        try:
            os.killpg(self._child.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            if not self._exited(0):
                raise

    def _drain(self):
        deadline = None
        total = 0
        suffix = line = b""
        try:
            fd = self._child.stderr.fileno()
            while not self._stop.is_set():
                data = b""
                timeout = 0.25
                if select.select([fd], [], [], timeout)[0]:
                    data = os.read(fd, 4096)
                    if not data:
                        return
                    if deadline is None:
                        deadline = monotonic() + 15
                    total += len(data)
                    sample = suffix + data.lower()
                    if self._classification == "other":
                        self._classification = next((outcome for marker, outcome in _CATEGORIES.items()
                                                     if marker in sample), "other")
                    *complete, line = (line + data).split(b"\n")
                    line = line[:_REASON_LINE]  # Its beginning: a longer line can never end up as a code.
                    if self.peer_reason is None:
                        self.peer_reason = next((code for code in PEER_REASONS if code.encode() in complete), None)
                    suffix = sample[-64:]
                if total > 65536 or (deadline is not None and data and monotonic() >= deadline):
                    break
            if not self._stop.is_set():
                # The leader is still unreaped. Close the protocol and signal its owned group.
                self._signal_group(signal.SIGTERM)
                try:
                    self.stream.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                if not self._stop.wait(5):
                    self._signal_group(signal.SIGKILL)
        finally:
            self._drained.set()

    def outcome(self, deadline):
        from .cross_pair import Diagnostic

        if not self._drained.wait(max(0, deadline - monotonic())):
            return Diagnostic("other", None, None)
        with self._lifecycle:
            if not self._closed and not self._exited(max(0, deadline - monotonic())):
                return Diagnostic("other", None, None)
            self.close()
            code = self._child.returncode
        return Diagnostic(self._classification, code if code >= 0 else None, -code if code < 0 else None)

    def close(self):
        with self._lifecycle:
            self._close()

    def _close(self):
        if self._closed:
            if self._cleanup_failed:
                raise ProtocolRefusal("cross_transport_ssh_failed", "SSH process group cleanup is unconfirmed.")
            return
        self._closed = True
        self._cleanup_failed = True
        self.stream.close()
        # Wait until the drain thread can no longer signal. Retain the unreaped
        # group leader until all group signals are complete to prevent PID reuse.
        self._stop.set()
        self._thread.join()
        try:
            from .adapters.headless_template import _group_terminal
            grace = monotonic() + 5
            self._signal_group(signal.SIGTERM)
            self._exited(max(0, grace - monotonic()))
            # A terminated leader does not prove that delegated helpers have stopped.
            while not _group_terminal(self._child.pid, allow_absent=True):
                left = grace - monotonic()
                if left <= 0:
                    self._signal_group(signal.SIGKILL)
                    break
                select.select([], [], [], min(0.05, left))
            self._child.wait(timeout=5)
            try:
                os.killpg(self._child.pid, 0)
            except ProcessLookupError:
                self._cleanup_failed = False
                return
            raise ProtocolRefusal("cross_transport_ssh_failed", "SSH process group cleanup is unconfirmed.")
        except (OSError, subprocess.TimeoutExpired):
            raise ProtocolRefusal("cross_transport_ssh_failed", "SSH process group cleanup is unconfirmed.") from None
        finally:
            self._child.stderr.close()

    def _exited(self, timeout):
        if hasattr(select, "kqueue"):
            with closing(select.kqueue()) as queue:
                event = select.kevent(self._child.pid, filter=select.KQ_FILTER_PROC,
                                      flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT)
                try:
                    return bool(queue.control([event], 1, timeout))
                except ProcessLookupError:
                    return True
        deadline = monotonic() + timeout
        while True:
            if os.waitid(os.P_PID, self._child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                return True
            remaining = deadline - monotonic()
            if remaining <= 0:
                return False
            select.select([], [], [], min(0.02, remaining))

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


@dataclass(frozen=True)
class SshRuntime:
    """Machine-local qualification for the installed client and isolated helper configuration."""
    qualify: object
    unqualified_detail: str = UNQUALIFIED

    def open(self, target, *, bootstrap):
        if not callable(self.qualify) or self.qualify(_SSH_EXECUTABLE, target, bootstrap) is not True:
            raise ProtocolRefusal("cross_runtime_unsupported", self.unqualified_detail)
        return SshProcess(target, bootstrap=bootstrap)
