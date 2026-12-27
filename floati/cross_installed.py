"""Installed, local-only inventory for the attended stdio configuration."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import errno
from hashlib import sha256
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
from types import SimpleNamespace

from .cross_attended import verified_start
from .cross_gate import GateImage
from .cross_journal import CHECKPOINT, parse_checkpoint, require_staging_absent, staging_tokens
from .cross_keystore import IntentDirectory, ReadOutcome, WriteOutcome, _trusted_helper
from .errors import ProtocolRefusal
from .framing import FrameError, decode_frames, encode_frame
from .root import FloatiRoot
from .jsonl import _locked_path
from .quiet_window import NativeHost
from .wake_timeout_forensics import LSOF_CANDIDATES


_CONFIG = "cross-endpoint.json"
_GATE = "gate-state"
_LIMIT = 256 * 1024
_STORE_INTENTS = "store-intents"  # Teardown measures this after all key removals.


def _refusal():
    return ProtocolRefusal("cross_enable_inventory_unproved", "The installed cross-machine inventory is unproved.")


@contextmanager
def _directory(path):
    """Serialize cooperating roots at the destination, including create and delete."""
    if path.resolve(strict=True) != path:
        raise _refusal()
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        # A directory fd cannot be fdopened as a Python stream. The bounded
        # lock needs only fileno; this context owns the directory descriptor.
        handle = SimpleNamespace(fileno=lambda: fd)
        with _locked_path(path, exclusive=True, relative=path.name, _open_handle=lambda: nullcontext(handle)):
            info = os.fstat(fd)
            if (info.st_uid != os.getuid() or info.st_mode & 0o022
                    or not os.path.samestat(info, path.lstat())):
                raise _refusal()
            yield fd
            if not os.path.samestat(info, path.lstat()):
                raise _refusal()
    finally:
        os.close(fd)


def _read(fd, name):
    try:
        source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:  # A link in the file's place.
            raise _refusal() from None
        raise
    with os.fdopen(source, "rb") as handle:
        info = os.fstat(source)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_nlink != 1 or info.st_size > _LIMIT):
            raise _refusal()
        payload = handle.read(_LIMIT + 1)
        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if (len(payload) != info.st_size or info.st_ctime_ns != current.st_ctime_ns
                or not os.path.samestat(info, current)):
            raise _refusal()
        return payload


def _create(fd, name, payload):
    descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(descriptor)
    os.fsync(fd)


_CONFIG_V1 = frozenset({"enable_id", "enable_generation", "token", "root", "schema_version", "unit"})


def _config_keys(version):
    """v1 has no listener and unit `none`; v2 (NET-LAN-1b) adds the approved binds and names the unit."""
    if type(version) is not int:
        return None
    return {1: _CONFIG_V1, 2: _CONFIG_V1 | {"listen"}}.get(version)


def _platform_unit():
    return {"darwin": "launchd", "linux": "systemd-user"}.get(sys.platform)


def _config_unit_listen(row):
    if row["schema_version"] == 1:
        return row["unit"] == "none"
    listen = row["listen"]
    if (row["unit"] != _platform_unit() or not isinstance(listen, list) or not listen
            or sorted(set(listen)) != listen or not all(isinstance(spec, str) for spec in listen)):
        return False
    from .cross_listen import bind_spec

    try:
        return all(bind_spec(spec) == spec for spec in listen)
    except ProtocolRefusal:
        return False


def configured_root(install):
    """Use only the launcher's install and the closed, locally owned configuration."""
    try:
        with _directory(install / ".floati-install") as fd:
            payload = _read(fd, _CONFIG)
        if payload is None:
            raise _refusal()
        row, = decode_frames(payload)
        if (not isinstance(row, dict) or set(row) != _config_keys(row.get("schema_version"))
                or not _config_unit_listen(row) or type(row["enable_generation"]) is not int
                or not 1 <= row["enable_generation"] < 2**53 or row["enable_id"] == row["token"]
                or any(not isinstance(row[key], str) or not re.fullmatch("[0-9a-f]{32}", row[key])
                       for key in ("enable_id", "token"))
                or not isinstance(row["root"], str) or encode_frame(row) != payload):
            raise _refusal()
        root = FloatiRoot.open_direct_home(row["root"])
        if str(root.tenant_home) != row["root"]:
            raise _refusal()
        return root, payload
    except (OSError, ValueError, RuntimeError, RecursionError):
        raise _refusal() from None


def observe_stdio(record):
    """A legacy or foreign identity cannot prove a registration inert.

    Reads a stdio endpoint (schema 2) and a LAN listener (schema 1) alike, by its
    owning process: "stdio" while that process is alive, "inert" once it is gone.
    """
    token = record.get("start_token")
    pid = record.get("pid")
    syntax = {"linux": r"linux:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}:[1-9][0-9]*:[0-9]+",
              "darwin": r"darwin:[1-9][0-9]*:[0-9]+:[1-9][0-9]*:[0-9]+"}.get(sys.platform)
    if (record.get("schema_version") not in (1, 2) or type(pid) is not int or not 0 < pid < 2**31
            or not syntax or not isinstance(token, str) or not re.fullmatch(syntax, token)):
        return "pending"
    try:
        return "stdio" if NativeHost().matches(pid, token) else "inert"
    except (OSError, ValueError, ProtocolRefusal):
        return "pending"


_UNIT_ENTRIES = 256
_UNIT_BYTES = 64 * 1024


def _user_unit_directories():
    """Where the user's service manager loads per-user units from on this platform."""
    home = Path.home()
    return {"darwin": (home / "Library/LaunchAgents",),
            "linux": (home / ".config/systemd/user",)}.get(sys.platform, ())


def token_unit_absent(directories, token):
    """True when no file the user's service manager loads carries `token`.

    None when a directory or a file in it cannot be measured within bounds.
    """
    needle = token.encode("ascii")
    for directory in directories:
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if len(entries) > _UNIT_ENTRIES:
            return None
        for entry in entries:
            try:
                if not entry.is_file():
                    continue
                with open(entry.path, "rb") as handle:
                    content = handle.read(_UNIT_BYTES + 1)
            except OSError:
                return None
            if len(content) > _UNIT_BYTES:
                return None
            if needle in content:
                return False
    return True


def tcp_listeners_absent(pids):
    """True when lsof sees every pid and no TCP listener owned by any of them.

    None, an UNKNOWN that keeps disable pending, when lsof is missing or
    untrusted, cannot see each process, or answers anything else.
    """
    executable = next((path for path in map(Path, LSOF_CANDIDATES) if _trusted_helper(path)), None)
    if executable is None or not pids:
        return None
    selector = (str(executable), "-w", "-nP", "-a", "-p", ",".join(str(pid) for pid in sorted(pids)))
    environment = {"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    try:
        # The control: every owner is visible to this lsof by its working directory.
        seen = subprocess.run((*selector, "-d", "cwd", "-F", "p"), capture_output=True, env=environment,
                              timeout=10, check=False)
        listening = subprocess.run((*selector, "-iTCP", "-sTCP:LISTEN", "-F", "pn"), capture_output=True,
                                   env=environment, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    visible = {line for line in seen.stdout.splitlines() if line.startswith(b"p")}
    if seen.returncode != 0 or visible != {b"p%d" % pid for pid in pids}:
        return None
    if listening.returncode == 0 and any(line.startswith(b"n") for line in listening.stdout.splitlines()):
        return False
    # lsof exits 1 both for "nothing matched" and for errors; only silence is absence.
    if listening.returncode == 1 and not listening.stdout and not listening.stderr:
        return True
    return None


def tcp_listening_ports(pid):
    """The TCP ports `pid` listens on, as a trusted lsof reads them; None when it cannot answer."""
    executable = next((path for path in map(Path, LSOF_CANDIDATES) if _trusted_helper(path)), None)
    if executable is None or type(pid) is not int or pid <= 0:
        return None
    environment = {"LC_ALL": "C", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    try:
        listening = subprocess.run((str(executable), "-w", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN",
                                    "-F", "n"), capture_output=True, env=environment, timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if listening.returncode == 1 and not listening.stdout and not listening.stderr:
        return set()
    if listening.returncode != 0:
        return None
    ports = set()
    for line in listening.stdout.splitlines():
        if line.startswith(b"n"):
            port = line.rpartition(b":")[2]
            if not port.isdigit():
                return None
            ports.add(int(port))
    return ports


class InstalledInventory:
    def __init__(self, root, store, install):
        self.root, self.store = root, store
        self.metadata = install / ".floati-install"
        self.cross = root.tenant_home / "cross"
        self.store_intents = IntentDirectory(root.tenant_home)
        self.unit_directories = _user_unit_directories()
        self._endpoints = None
        self._revoked = frozenset()
        self._stopping = False
        self._intended = frozenset()
        self.kept = []  # Files of a pairing window that the last inventory could not attribute.
        self.launch_config = None

    def _config(self, start):
        verified_start(start)
        plan = start["plan"]
        if plan["root"] != str(self.root.tenant_home):
            raise _refusal()
        row = {key: start[key] for key in ("enable_id", "enable_generation", "token")} | {
            "root": str(self.root.tenant_home), "schema_version": 1, "unit": plan["unit"]}
        if plan["listen"]:
            row.update(schema_version=2, listen=list(plan["listen"]))
        if not _config_unit_listen(row):
            raise _refusal()
        return encode_frame(row)

    def expected(self, item, start):
        config = self._config(start)
        if item in ("configuration", "sentinel"):
            return sha256(config).hexdigest()
        return sha256(item.encode("ascii") + b"\0" + config).hexdigest()

    def _file_state(self, item, fd, start):
        config = self._config(start)
        if item in ("configuration", "unit"):
            # The no-unit choice is attested by the installed configuration.
            # A physical unit absence/loadability claim requires its own OS check.
            value = _read(fd, _CONFIG)
            if value is None:
                return "safe_absent"
            return "owned" if value == config or self._unfinished(item, value, config) else "disputed"
        owner = _read(fd, "gate-owner")
        gate = _read(fd, _GATE)
        if gate is None and owner is None:
            return "safe_absent"
        if owner is None or (gate is None and not self._stopping):
            return "disputed"
        # A stop removes the image first. Killed there, it left only this record, which still proves whose the gate was.
        named = re.search("cross-" + start["enable_id"] + "-g[1-9][0-9]*", owner.decode("ascii", "replace"))
        journal_id = named[0] if named else f"cross-{start['enable_id']}-g1"
        wanted = encode_frame({"token": start["token"], "journal_id": journal_id})
        if owner != wanted:
            return "owned" if gate is None and self._unfinished(item, owner, wanted) else "disputed"
        if gate is None or self._unfinished(item, gate, GateImage.empty(journal_id).encoded()):
            return "owned"
        return "owned" if GateImage.decode(gate).journal_id == journal_id else "disputed"

    def _unfinished(self, item, found, wanted):
        """Under a stop, the start of the exact bytes that this enable's sealed intent was about to write."""
        return self._stopping and item in self._intended and wanted.startswith(found)

    @staticmethod
    def _gate_journal(fd):
        """The journal ID in the owner record, which is whole wherever `_file_state` accepted an image."""
        return decode_frames(_read(fd, "gate-owner"))[0]["journal_id"]

    def unattributed(self, item, start):
        """The files that made `item` disputed. Teardown keeps them, so the person is told their names."""
        folder, names = (self.cross, ("gate-owner", _GATE)) if item == "gate" else (self.metadata, (_CONFIG,))
        if item == "gate":
            try:
                owner = decode_frames((folder / "gate-owner").read_bytes())[0]
                if owner["token"] == start["token"]:
                    names = (_GATE,)
            except (OSError, FrameError, LookupError, TypeError):
                pass
        return [folder / name for name in names if os.path.lexists(folder / name)]

    @staticmethod
    def teardown_last(start):
        """Items teardown removes only after its final checks pass, in order.

        The configuration is uninstall's link from the install back to the root. With no
        unit requested, the `unit` item is attested by that same file, so it follows it.
        A real unit is not here: it must be unloaded before the checks signal any listener.
        """
        return ("configuration",) if start["plan"]["unit"] != "none" else ("configuration", "unit")

    def listener_unit(self, plan):
        from .cross_unit import listener_unit

        return listener_unit(plan["root"], plan["unit"], self.unit_directories)

    def _unit_document(self, start, unit):
        from .cross_unit import unit_document

        return unit_document(start["plan"]["unit"], unit.label, str(self.metadata.parent / "scripts" / "floati"),
                             start["token"], start["plan"]["root"])

    def _unit_state(self, start):
        """A listen plan's unit, measured: its exact file, or no file and nothing loaded under its label.

        A label loaded with no file is this root's by derivation, so teardown may unload it.
        """
        unit = self.listener_unit(start["plan"])
        try:
            payload = None if unit is None else unit.read()
        except (OSError, ValueError):
            return "disputed"
        if unit is None:
            return "disputed"
        if payload is None:
            return {"absent": "safe_absent", "loaded": "owned"}.get(unit.state(), "disputed")
        return "owned" if payload == self._unit_document(start, unit) else "disputed"

    def _pair_material(self):
        from .cross_pair_installed import PairMaterial

        return PairMaterial(self.root, self.store, self.journal)

    def read(self, item, start, proof):
        if self.expected(item, start) != proof:
            return "disputed", None
        if item.startswith("pair:"):
            # Teardown removed the gate image before any pair item (items run sorted).
            parts = set(self._pair_material().observe(item.removeprefix("pair:")).values())
            state = "safe_absent" if parts == {"absent"} else "disputed" if "unknown" in parts else "owned"
        elif item == "unit" and start["plan"]["unit"] != "none":
            state = self._unit_state(start)
        elif item in ("configuration", "unit", "gate"):
            with _directory(self.cross if item == "gate" else self.metadata) as fd:
                state = self._file_state(item, fd, start)
        elif item == "sentinel":
            current = self.store.observe("sentinel")
            if current.outcome is ReadOutcome.CONFIRMED_ABSENT:
                state = "safe_absent"
            elif current.outcome is ReadOutcome.PRESENT and current.value == self._config(start):
                state = "owned"
            else:
                state = "disputed"
        elif item == "ballast":
            return self.journal.inspect_enable_ballast(start)
        elif item == _STORE_INTENTS:
            state = self.store_intents.observe()
        else:
            state = "disputed"
        return state, proof if state == "owned" else None

    def create(self, item, start):
        payload = self._config(start)
        if item == "sentinel":
            if self.store.replace(item, None, payload) is not WriteOutcome.APPLIED:
                raise _refusal()
        elif item == "configuration":
            with _directory(self.metadata) as fd:
                _create(fd, _CONFIG, payload)
        elif item == "unit" and start["plan"]["unit"] != "none":
            # Written only: the unit loads after enable completes, so its first start finds a complete enable.
            unit = self.listener_unit(start["plan"])
            if unit is None:
                raise _refusal()
            unit.write(self._unit_document(start, unit))
        elif item == "gate":
            with _directory(self.cross) as fd:
                if self._file_state(item, fd, start) != "safe_absent":
                    raise _refusal()
                journal_id = parse_checkpoint(_read(fd, CHECKPOINT))["journal_id"]
                if not re.fullmatch("cross-" + start["enable_id"] + r"-g[1-9][0-9]*", journal_id):
                    raise _refusal()
                _create(fd, "gate-owner", encode_frame({"token": start["token"], "journal_id": journal_id}))
                _create(fd, _GATE, GateImage.empty(journal_id).encoded())
        else:
            raise _refusal()

    def remove(self, item, start, proof):
        if proof != self.expected(item, start):
            raise _refusal()
        if item == _STORE_INTENTS:
            self.store_intents.remove()
        elif item.startswith("pair:"):
            # The caller holds the journal lock, so the gate part is only read here.
            self._pair_material().dispose(item.removeprefix("pair:"), gate=False)
        elif item == "sentinel":
            if self.store.replace(item, self._config(start), None) is not WriteOutcome.APPLIED:
                raise _refusal()
        elif item == "unit" and start["plan"]["unit"] != "none":
            # Unloaded and proved before the file goes, and before checks() signals any listener.
            unit = self.listener_unit(start["plan"])
            if unit is None or not unit.remove():
                raise _refusal()
        elif item in ("configuration", "gate"):
            with _directory(self.cross if item == "gate" else self.metadata) as fd:
                if self._file_state(item, fd, start) != "owned":
                    raise _refusal()
                gate = _read(fd, _GATE) if item == "gate" else None
                if gate is not None and not GateImage.empty(self._gate_journal(fd)).encoded().startswith(gate):
                    image = GateImage.decode(gate)
                    # Only entries of pairs the stop has already revoked may go with the image.
                    if not image.pair_ids() <= self._revoked:
                        raise _refusal()
                    for pair_id in image.pair_ids():
                        image = image.retire(pair_id)
                    if image != GateImage.empty(image.journal_id):
                        raise _refusal()
                elif item == "configuration":
                    # The SSH device check adds this record to the same directory. It goes first, so an
                    # interrupted removal still finds the configuration and starts here again.
                    from .cross_ssh_qualification import QUALIFICATION

                    if _read(fd, QUALIFICATION) is not None:
                        os.unlink(QUALIFICATION, dir_fd=fd)
                for name in ((".gate-state.tmp", _GATE, "gate-owner") if item == "gate" else (_CONFIG,)):
                    if _read(fd, name) is not None:
                        os.unlink(name, dir_fd=fd)
                        os.fsync(fd)
        else:
            raise _refusal()

    def inventory(self, start, records):
        self._config(start)
        endpoints = tuple(row for row in records if row["kind"] == "remote_endpoint_registered")
        if (not any(row.get("phase") == "disable_started" and row.get("enable_id") == start["enable_id"]
                    and row.get("enable_generation") == start["enable_generation"] for row in records)
                or any((row.get("enable_id"), row.get("enable_generation"))
                       != (start["enable_id"], start["enable_generation"]) for row in endpoints)):
            raise _refusal()
        self._endpoints = self._config(start), endpoints
        self._stopping = True
        self._intended = frozenset(row["item"] for row in records if row["kind"] == "cross_inventory_item"
                                   and row.get("phase") == "intent" and row.get("token") == start["token"])
        # An opening's only material is its token-owned staging directory: it must be gone. A pairing
        # whose process died left it behind, and the stop above already denies that pairing.
        from .cross_pair_material import recover_dead_pairings

        from .cross_channel import KEY, clear_unfinished_key
        from .cross_pair_installed import WINDOW_RECORD, clear_dead_window

        # Before an enable completes no pairing can start, and its gate image may still be cut short.
        completed = any(row.get("phase") == "enable_complete" for row in records)
        if completed and recover_dead_pairings(
                self.cross, self.store, self.journal, locked_records=records) != "confirmed_absent":
            raise _refusal()
        self.kept = []
        for name, clear in ((KEY, clear_unfinished_key), (WINDOW_RECORD, clear_dead_window)):
            if not clear(self.cross):  # The key first: without a sound one the window's socket has no address.
                self.kept = [self.cross / name]
                raise _refusal()
        require_staging_absent(self.cross, staging_tokens(records))
        self._revoked = frozenset(row["pair_id"] for row in records if row["kind"] == "cross_pair_revoked")
        pairs = {f"pair:{row['pair_id']}" for row in records if row["kind"] == "cross_pair_active"}
        return {item: self.expected(item, start) for item in (_STORE_INTENTS, *sorted(pairs))}

    def checks(self, start):
        if self._endpoints is None or self._endpoints[0] != self._config(start):
            return {}
        if self.store.observe("anchor").outcome is not ReadOutcome.CONFIRMED_ABSENT:
            return {}
        for record in self._endpoints[1]:
            if observe_stdio(record) == "stdio" and record["pid"] != os.getpid():
                try:
                    NativeHost().signal(record["pid"], record["start_token"], signal.SIGTERM)
                except (OSError, ProtocolRefusal):
                    pass
        # Signal delivery is not a death receipt. A still-live child or an
        # unreadable identity leaves disable pending for another observation.
        states = [observe_stdio(record) for record in self._endpoints[1]]
        checks = {}
        if "stdio" in states:
            checks["no_live_endpoint"] = False
        elif all(state == "inert" for state in states):
            checks["no_live_endpoint"] = True
        # §7 measures listeners on the inventoried addresses and the requested
        # unit. The listeners to observe are those of the enable's own
        # processes: this one and every registered endpoint still alive. A
        # listen plan's unit item was unloaded and removed before these checks,
        # so its manager cannot restart a listener here. The unit check
        # measures that no loadable unit file carries the token.
        owners = {os.getpid(), *(record["pid"] for record, state in zip(self._endpoints[1], states)
                                 if state == "stdio")}
        listeners = tcp_listeners_absent(owners)
        if listeners is not None:
            # R8.4: every local request channel (the listener's, each SSH endpoint's) is measured with the sockets.
            # A channel is gone only when both measurements say so: no owner's own record names a process not proved
            # gone (a listener stranded under an older channel name is still live), and no channel entry is left
            # under the name the key gives now.
            from .cross_channel import channels_live, channels_present

            checks["no_listener"] = (listeners and not channels_live(self.cross)
                                     and not channels_present(self.cross))
        unit = token_unit_absent(self.unit_directories, start["token"])
        if unit is not None:
            checks["unit_absent"] = checks["unit_not_loadable"] = unit
            if start["plan"]["unit"] != "none":
                # A listen plan's label must also be unknown to its manager.
                manager = self.listener_unit(start["plan"])
                loaded = None if manager is None else manager.state()
                if loaded is None:
                    del checks["unit_not_loadable"]
                else:
                    checks["unit_not_loadable"] = unit and loaded == "absent"
        return checks

    def verify_endpoint(self, record, owner):
        if owner is not self:
            return "pending"
        if self.launch_config is not None:
            with _directory(self.metadata) as fd:
                if _read(fd, _CONFIG) != self.launch_config:
                    return "pending"
        return observe_stdio(record)

    def start_stdio(self):
        from .cross_lan import LanTransport, StdioEndpoint
        from .cross_lan_tls import TlsRuntime

        try:
            token = NativeHost().identity(os.getpid())
        except (OSError, ValueError):
            token = None
        if not token:
            raise ProtocolRefusal("cross_endpoint_unproved", "The native endpoint process is unproved.")
        transport = LanTransport(self.journal, TlsRuntime.current())
        return StdioEndpoint(transport, self.journal, token, owner=self)

    def open_pair_window(self):
        """The relay's window: published by a live opening's owner, checked again at each use."""
        from .cross_pair_installed import WindowProvider

        return WindowProvider(self).open()

    def serve_ingress(self, session):
        raise ProtocolRefusal("cross_endpoint_unproved", "The authenticated ingress consumer is unavailable.")
