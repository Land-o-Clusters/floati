"""The cross-machine listener's background service (NET-LAN-1b-ii).

One unit per root, labelled by `cross_listen.unit_label`. Only `cross enable --listen`,
approved at a terminal, writes and loads one. The unit manager is reached only through
`_run`, with the fixed argv vectors below.
"""
from __future__ import annotations

import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import stat
import subprocess
import time

from .copy import register
from .errors import ProtocolRefusal


_DRAFT = "DRAFT-OPUS 2026-12-14"
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("cross.enable.done.listening",
     "Cross-machine is on for {root} and listening on {addresses}. To pair a machine, see floati cross pair show --help.",
     "C3, enable done and every address read back listening; " + _DRAFT),
    ("cross.enable.done.starting",
     "Cross-machine is on for {root}. Its listener service is starting; "
     "floati cross status --root {root} shows when it is listening.",
     "C3, enable done and the readback unconfirmed within its bound; " + _DRAFT),
    ("cross.enable.listener_failed.detail",
     "Cross-machine is on for {root}, but its listener service {label} did not start.",
     "enable done, the unit did not load, detail; " + _DRAFT),
    ("cross.enable.listener_failed.remedy",
     "floati cross status --root {root} shows the service state. To try again, run "
     "floati cross disable --root {root}, then floati cross enable --root {root} --listen {address}.",
     "enable done, the unit did not load, remedy; " + _DRAFT),
    ("cross.status.listener.listening", "Listening on {address}.", "cross status, listener row; " + _DRAFT),
    ("cross.status.listener.not_yet", "The background service is running but is not yet listening on {address}.",
     "cross status, listener row; " + _DRAFT),
    ("cross.status.listener.stopped", "Not listening on {address}: the background service is not running.",
     "cross status, listener row; " + _DRAFT),
    ("uninstall.cross.enabled.detail", "Cross-machine is on in {root}.", "uninstall refusal (a), detail; " + _DRAFT),
    ("uninstall.cross.enabled.remedy", "Run floati cross disable --root {root} first, then uninstall.",
     "uninstall refusal (a), remedy; " + _DRAFT),
    ("uninstall.cross.unit.detail", "A cross-machine listener service, {label}, is still installed.",
     "uninstall refusal (b), detail; " + _DRAFT),
    ("uninstall.cross.unit.remedy", "Run floati cross disable --root {root} to remove it, then uninstall.",
     "uninstall refusal (b), remedy; " + _DRAFT),
    ("uninstall.cross.unknown.detail",
     "Floati cannot tell whether cross-machine is on in {root}, so it did not uninstall.",
     "uninstall refusal (c), detail; " + _DRAFT),
    ("uninstall.cross.unknown.remedy", "floati cross status --root {root} --repair checks the record.",
     "uninstall refusal (c), remedy; " + _DRAFT),
    ("uninstall.cross.stopping.detail", "Cross-machine is still being turned off in {root}.",
     "uninstall refusal (d), detail; " + _DRAFT),
    ("uninstall.cross.stopping.remedy", "Run floati cross disable --root {root} to finish, then uninstall.",
     "uninstall refusal (d), remedy; " + _DRAFT),
)}
LAUNCHCTL = "/bin/launchctl"
READBACK_SECONDS = 10.0
_LIMIT = 64 * 1024
_MARKER = re.compile(rb"floati-cross-listener token=([0-9a-f]{32}) root=((?:[0-9a-f]{2})+) launcher=((?:[0-9a-f]{2})+)")
_LABEL_FILE = re.compile(r"com\.landoclusters\.floati\.cross\.[0-9a-f]{32}\.plist|floati-cross-[0-9a-f]{32}\.service")


def unit_document(unit, label, launcher, token, root):
    """The exact unit bytes. The first comment carries the token the teardown's unit check looks for."""
    marker = f"floati-cross-listener token={token} root={root.encode('utf-8').hex()} launcher={launcher.encode('utf-8').hex()}"
    arguments = [launcher, "cross", "listen"]
    if unit == "launchd":
        body = plistlib.dumps({"Label": label, "ProgramArguments": arguments, "RunAtLoad": True, "KeepAlive": True,
                               "ThrottleInterval": 30}, fmt=plistlib.FMT_XML, sort_keys=True)
        head, plist, rest = body.partition(b"<plist ")
        return head + f"<!-- {marker} -->\n".encode("ascii") + plist + rest
    if unit == "systemd-user":
        from .wake_daemon_systemd import _quote_exec_start

        return "\n".join((f"# {marker}", "[Unit]", "Description=Floati cross-machine listener", "", "[Service]",
                          "Type=simple", f"ExecStart={_quote_exec_start(arguments)}", "Restart=always", "RestartSec=30",
                          "", "[Install]", "WantedBy=default.target", "")).encode("utf-8")
    raise ValueError("unknown unit manager")


def unit_identity(unit, payload):
    """What an exact unit document names, or None for any other bytes."""
    from .cross_listen import unit_label

    found = _MARKER.search(payload) if isinstance(payload, bytes) else None
    if found is None:
        return None
    try:
        token = found[1].decode("ascii")
        root, launcher = (bytes.fromhex(found[index].decode("ascii")).decode("utf-8") for index in (2, 3))
        label = unit_label(root, unit)
        if unit_document(unit, label, launcher, token, root) != payload:
            return None
    except ValueError:
        return None
    return {"label": label, "launcher": launcher, "token": token, "root": root}


def _run(argv):
    # The environment is inherited: `systemctl --user` reaches the user's manager through it.
    return subprocess.run(list(argv), capture_output=True, text=True, timeout=10, check=False)


def _systemctl():
    from .wake_daemon_systemd import _default_systemctl_locator

    return _default_systemctl_locator()


def _sync(directory):
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError:
        return
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _private_directory(path):
    missing = []
    while not os.path.lexists(path):
        missing.append(path)
        path = path.parent
    for level in reversed(missing):
        level.mkdir(mode=0o700)
        level.chmod(0o700)


class ListenerUnit:
    """One root's unit file and its manager, spoken to only through the fixed vectors."""

    def __init__(self, unit, label, directory, *, runner=None, uid=None, systemctl=None, pid_alive=None):
        if unit not in ("launchd", "systemd-user"):
            raise ValueError("unknown unit manager")
        self.unit, self.label, self.directory = unit, label, Path(directory)
        self.path = self.directory / (label + ".plist" if unit == "launchd" else label)
        self.uid = os.getuid() if uid is None else uid
        self._runner, self._systemctl, self._pid_alive = runner, systemctl, pid_alive

    def _call(self, *argv):
        if self.unit == "launchd":
            argv = (LAUNCHCTL, *argv)
        else:
            executable = self._systemctl or _systemctl()
            if executable is None:
                return None
            argv = (executable, "--user", *argv)
        try:
            return (_run if self._runner is None else self._runner)(argv)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _target(self):
        return f"gui/{self.uid}/{self.label}"

    def read(self):
        """The unit file's bytes, or None when absent. Anything but this user's private regular file raises."""
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(descriptor)
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_size > _LIMIT):
                raise ValueError("the unit file is not this user's private regular file")
            return handle.read(_LIMIT + 1)

    def write(self, payload):
        """Publish the exact bytes under the label, staged and then linked, never over an existing file."""
        _private_directory(self.directory)
        staging = self.directory / f".{self.path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
        descriptor = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(descriptor, 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(descriptor)
            os.link(staging, self.path)
        finally:
            staging.unlink(missing_ok=True)
        _sync(self.directory)

    def state(self):
        """"loaded", "absent", or None when the manager cannot answer."""
        if self.unit == "launchd":
            shown = self._call("print", self._target())
            return None if shown is None else {0: "loaded", 113: "absent"}.get(shown.returncode)
        shown = self._call("show", "-p", "LoadState", "--value", self.label)
        if shown is None or shown.returncode != 0:
            return None
        return {"loaded": "loaded", "not-found": "absent"}.get(shown.stdout.strip())

    def process(self):
        """`(answered, pid)` from one question about the process under this label.

        An answered question with no pid says that none runs. A failed one says nothing either way.
        """
        from .wake_daemon_launchd import _launchctl_print_pid

        if self.unit == "launchd":
            shown = self._call("print", self._target())
            if shown is None or shown.returncode not in (0, 113):
                return False, None
            return True, None if shown.returncode else _launchctl_print_pid(str(shown.stdout))
        shown = self._call("show", "-p", "MainPID", "--value", self.label)
        try:
            value = int(shown.stdout.strip()) if shown is not None and shown.returncode == 0 else None
        except ValueError:
            value = None
        return value is not None, value or None

    def pid(self):
        """The pid the unit manager reports for this label, or None."""
        return self.process()[1]

    def load(self):
        if self.unit == "launchd":
            done = self._call("bootstrap", f"gui/{self.uid}", str(self.path))
            return done is not None and done.returncode == 0
        for argv in (("daemon-reload",), ("enable", "--now", self.label)):
            done = self._call(*argv)
            if done is None or done.returncode != 0:
                return False
        return True

    def remove(self):
        """Unload and prove it, then unlink. False leaves the file for another attempt."""
        if self.unit == "launchd":
            from .wake_daemon_launchd import _default_pid_alive, prove_launchd_stop

            stop = prove_launchd_stop(lambda: self._call("print", self._target()),
                                      lambda: self._call("bootout", self._target()),
                                      self._pid_alive or _default_pid_alive)
            if not stop.proven:
                return False
        else:
            self._call("disable", "--now", self.label)
            from .wake_daemon_systemd import systemd_says_stopped

            if not systemd_says_stopped(self._call("is-active", self.label)):
                return False
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        _sync(self.directory)
        if self.unit == "systemd-user":
            self._call("daemon-reload")
            return self.state() == "absent"
        return True


def listener_unit(root, unit, directories):
    from .cross_listen import unit_label

    return ListenerUnit(unit, unit_label(root, unit), directories[0]) if directories else None


def unit_pid(label, unit):
    """`cross listen`'s unit check: the pid this platform's unit manager reports for the label."""
    from .cross_installed import _user_unit_directories

    directories = _user_unit_directories()
    return ListenerUnit(unit, label, directories[0]).pid() if directories else None


def listening_addresses(records, listen, enable_id, pid, ports):
    """The approved addresses a registration, a live process and a TCP LISTEN agree on."""
    from .cross_attended import endpoint_bind_spec
    from .cross_installed import observe_stdio

    found = set()
    for record in records:
        if (record.get("kind") != "remote_endpoint_registered" or record.get("schema_version") != 1
                or record.get("enable_id") != enable_id or record.get("pid") != pid):
            continue
        try:
            spec, port = endpoint_bind_spec(record.get("approved")), record["bound"]["port"]
        except (ProtocolRefusal, KeyError, TypeError):
            continue
        if spec in listen and port in ports and observe_stdio(record) == "stdio":
            found.add(spec)
    return sorted(found)


def listening(effects, start, pid):
    from .cross_installed import tcp_listening_ports

    ports = tcp_listening_ports(pid)
    if not ports:
        return []
    return listening_addresses(effects.journal.inspect_disk().records, start["plan"]["listen"], start["enable_id"],
                               pid, ports)


def start_listener(effects, start, *, clock=time.monotonic, sleep=time.sleep):
    """After enable completes: load the unit, then read back for at most READBACK_SECONDS (C3).

    Gives the evidence, and whether the last question about the service's process was answered.
    """
    plan = start["plan"]
    unit = effects.listener_unit(plan)
    loaded = unit is not None and unit.load()
    measured, answered = [], True
    if loaded:
        deadline = clock() + READBACK_SECONDS
        while True:
            answered, pid = unit.process()
            measured = listening(effects, start, pid) if pid else []
            if measured == plan["listen"] or clock() >= deadline:
                break
            sleep(0.25)
    evidence = {"listener": {"label": None if unit is None else unit.label, "loaded": loaded, "listening": measured}}
    root = shlex.quote(plan["root"])
    if loaded and measured == plan["listen"]:
        evidence["message"] = COPY["cross.enable.done.listening"].format(root=root, addresses=", ".join(measured))
    elif loaded:
        evidence["message"] = COPY["cross.enable.done.starting"].format(root=root)
    else:
        label = evidence["listener"]["label"]
        evidence.update(code="cross_listener_unavailable",
                        detail=COPY["cross.enable.listener_failed.detail"].format(root=root, label=label),
                        remedy=COPY["cross.enable.listener_failed.remedy"].format(
                            root=root, address=" --listen ".join(plan["listen"])))
    return evidence, answered


def listener_rows(effects, records):
    """`cross status`: one row per approved address of the enabled plan, from one measurement."""
    from .cross_optin import _latest_start, _phases

    start = _latest_start(records)
    if start is None or "disable_started" in _phases(records, start) or not start["plan"].get("listen"):
        return []
    unit = effects.listener_unit(start["plan"])
    # One question decides between running and not: a second one must not overrule what the first one saw.
    answered, pid = (False, None) if unit is None else unit.process()
    measured = listening(effects, start, pid) if pid else []
    stopped = answered and pid is None and unit.state() in ("loaded", "absent")
    rows = []
    for address in start["plan"]["listen"]:
        if address in measured:
            rows.append({"address": address, "state": "listening",
                         "copy": COPY["cross.status.listener.listening"].format(address=address)})
        elif stopped:
            rows.append({"address": address, "state": "stopped",
                         "copy": COPY["cross.status.listener.stopped"].format(address=address)})
        elif pid is not None:
            rows.append({"address": address, "state": "not_listening",
                         "copy": COPY["cross.status.listener.not_yet"].format(address=address)})
        else:
            # The unit manager could not say whether the service runs: no claim either way.
            rows.append({"address": address, "state": "unknown", "copy": None})
    return rows


def remove_orphan_unit(root):
    """Disable, when the journal has no enable left to tear down: this root's unit, if its file names this root."""
    from .cross_installed import _platform_unit, _user_unit_directories

    kind, tenant = _platform_unit(), str(root.tenant_home)
    unit = None if kind is None else listener_unit(tenant, kind, _user_unit_directories())
    try:
        payload = None if unit is None else unit.read()
    except (OSError, ValueError):
        payload = b""
    if payload is None:
        return None
    identity = unit_identity(kind, payload)
    if identity is None or identity["root"] != tenant:
        raise ProtocolRefusal("cross_closeout_unproved", "A listener unit under this folder's label is not one Floati wrote.")
    return {"label": unit.label, "removed": unit.remove()}


def installed_units(directories):
    """Every exact cross listener unit in these directories, by what it names."""
    found = {}
    for directory in directories:
        try:
            names = sorted(entry.name for entry in os.scandir(directory))
        except FileNotFoundError:
            continue
        for name in names:
            if _LABEL_FILE.fullmatch(name) is None:
                continue
            kind = "launchd" if name.endswith(".plist") else "systemd-user"
            unit = ListenerUnit(kind, name.removesuffix(".plist"), directory)
            try:
                identity = unit_identity(kind, unit.read())
            except (OSError, ValueError):
                identity = None
            if identity is not None and identity["label"] == unit.label:
                found[str(unit.path)] = identity
    return list(found.values())


def _cross_state(tenant):
    """"on", "stopping" (a disable started and unfinished), "off", or "unknown" when the record cannot be read."""
    from .cross_journal import CrossJournal
    from .cross_optin import _latest_start, _phases
    from .root import FloatiRoot

    try:
        root = FloatiRoot.open_direct_home(tenant)
    except ProtocolRefusal:
        return "off"
    try:
        records = CrossJournal.for_root(root).inspect_disk().records
    except (OSError, ProtocolRefusal):
        return "unknown"
    start = _latest_start(records)
    phases = _phases(records, start)
    if start is None or "disable_complete" in phases:
        return "off"
    return "stopping" if "disable_started" in phases else "on"


def uninstall_refusal(destination, directories):
    """`uninstall` refuses while cross-machine is on, or while a listener unit of this install survives."""
    from .cross_installed import configured_root

    roots = set()
    try:
        root, _ = configured_root(Path(destination))
        roots.add(str(root.tenant_home))
    except ProtocolRefusal:
        pass
    launcher = str(Path(destination) / "scripts" / "floati")
    units = {identity["root"]: identity["label"] for identity in installed_units(directories)
             if identity["launcher"] == launcher}
    for tenant in sorted(roots | set(units)):
        state = _cross_state(tenant)
        if state == "off" and tenant in roots:
            # A stop removes this install's configuration before it completes, so this folder is an older copy.
            state = "unknown"
        if state == "unknown":
            return ProtocolRefusal("uninstall_cross_state_unknown",
                                   COPY["uninstall.cross.unknown.detail"].format(root=tenant),
                                   remedy=COPY["uninstall.cross.unknown.remedy"].format(root=shlex.quote(tenant)))
        if state == "on":
            return ProtocolRefusal("uninstall_cross_enabled",
                                   COPY["uninstall.cross.enabled.detail"].format(root=tenant),
                                   remedy=COPY["uninstall.cross.enabled.remedy"].format(root=shlex.quote(tenant)))
        if state == "stopping":
            # The launcher that finishes the disable must outlive it, unit or no unit.
            return ProtocolRefusal("uninstall_cross_disable_unfinished",
                                   COPY["uninstall.cross.stopping.detail"].format(root=tenant),
                                   remedy=COPY["uninstall.cross.stopping.remedy"].format(root=shlex.quote(tenant)))
    for tenant, label in sorted(units.items()):
        return ProtocolRefusal("uninstall_cross_listener_installed",
                               COPY["uninstall.cross.unit.detail"].format(label=label),
                               remedy=COPY["uninstall.cross.unit.remedy"].format(root=shlex.quote(tenant)))
    return None
