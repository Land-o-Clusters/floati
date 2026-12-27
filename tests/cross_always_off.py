"""OS-boundary interruption of the installed cross-machine life.

The interceptor watches every write, create, rename, unlink and directory
sync under the feature folders, plus every fixture key-store change. It does
not name files. A new durable file is a new point without a list edit.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
import builtins
import errno
import io
import json
import os
from pathlib import Path
import re
import secrets
import signal
import traceback
from unittest.mock import patch

from floati.cli import main
from floati.cross_authority import Capability
from floati.cross_journal import CrossJournal, Storage
from floati.cross_keystore import ReadOutcome
from floati.cross_pair_storage import JournalOpenings
from floati.errors import FloatiError, ProtocolRefusal
from tests import test_cross_optin as optin
from tests.temp_roots import REAL_TEMP_ROOT
from tempfile import TemporaryDirectory


LIFE = (
    "enable",
    "window",
    "channel",
    "endpoint",
    "pair",
    "send",
    "receive",
    "unpair",
    "compact",
    "disable",
    "enable",
    "disable",
)


class HarnessIncomplete(RuntimeError):
    """A way out failed because the harness did not stand in for the closed store."""
HEX = re.compile(r"[0-9a-f]{32,64}|(?<=journal-g)\d+")
PRODUCT = re.compile(r"/floati/(cross_[^/]+\.py)")


class Interrupted(BaseException):
    """The process ends at a durable boundary. Nothing below catches it."""


def _kind(path):
    name = Path(path).name
    return HEX.sub("*", name) if name else path


def _product_frame():
    for frame in reversed(traceback.extract_stack()[:-2]):
        match = PRODUCT.search(frame.filename.replace("\\", "/"))
        if match:
            return f"{match.group(1)}:{frame.lineno}"
    return "unknown:0"


class Boundary:
    """Count durable OS and key-store operations. Optionally stop at one."""

    def __init__(self, roots, *, cut=None, when="after", cause="kill", short=None, persist=None,
                 cut_operation=None, store_index=None, start=0, store_seen=0):
        self.roots = tuple(Path(root).resolve() for root in roots)
        self.cut = cut
        self.when = when
        self.cause = cause
        self.short = short
        self.persist = persist
        self.cut_operation = cut_operation
        self.store_index = store_index
        self.start = start
        self.store_seen = store_seen
        self.points = []
        self.fds = {}
        self.armed = False
        self.hit = False
        self._orig = {}
        self.opening = None

    def path_of(self, fd):
        if fd in self.fds:
            return self.fds[fd]
        try:
            return os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            return None

    def covers(self, path):
        if path is None:
            return False
        try:
            resolved = Path(os.fsdecode(path) if not isinstance(path, Path) else path)
            if not resolved.is_absolute():
                resolved = Path.cwd() / resolved
            resolved = resolved.resolve()
        except (OSError, RuntimeError, ValueError):
            return False
        return any(resolved == root or root in resolved.parents for root in self.roots)

    def resolve(self, path, dir_fd=None):
        if isinstance(path, int):
            return self.fds.get(path)
        text = os.fsdecode(path)
        if dir_fd is not None and not os.path.isabs(text):
            base = self.fds.get(dir_fd)
            if base is None:
                return None
            text = os.path.join(base, text)
        return text

    def next_n(self):
        return self.start + len(self.points) + 1

    def record(self, operation, path, *, writing=False, length=None):
        if not self.armed or not self.covers(path):
            return
        point = {
            "n": self.next_n(),
            "operation": operation,
            "kind": _kind(path),
            "path": str(path),
            "site": _product_frame(),
            "writing": writing,
            "length": length,
            "command": getattr(self, "command", None),
        }
        self.points.append(point)
        if self.cut is not None and point["n"] == self.cut:
            self.hit = True
            self.stop()

    def stop(self):
        if self.persist is not None:
            self.persist()
        if self.cause == "kill":
            os.kill(os.getpid(), signal.SIGKILL)
            raise Interrupted("killed")
        raise OSError(errno.ENOSPC, "injected full disk")

    def maybe_before(self, operation, path, **extra):
        if self.cut is not None and self.when == "before" and self.armed and self.covers(path):
            if self.next_n() == self.cut:
                self.points.append({
                    "n": self.next_n(), "operation": operation, "kind": _kind(path),
                    "path": str(path), "site": _product_frame(), "writing": extra.get("writing", False),
                    "length": extra.get("length"),
                    "command": getattr(self, "command", None),
                })
                self.hit = True
                self.stop()

    def install(self):
        boundary = self
        self._orig = {
            "open": os.open, "write": os.write, "replace": os.replace, "rename": os.rename,
            "unlink": os.unlink, "remove": os.remove, "fsync": os.fsync, "mkdir": os.mkdir,
            "rmdir": os.rmdir, "truncate": os.truncate, "ftruncate": os.ftruncate,
            "close": os.close, "ioopen": io.open, "fdopen": os.fdopen, "bopen": builtins.open,
        }

        def tracked_open(path, flags, mode=0o777, *, dir_fd=None):
            target = boundary.resolve(path, dir_fd)
            creating = bool(flags & (os.O_CREAT | os.O_EXCL | os.O_TRUNC))
            if creating:
                boundary.maybe_before("create", target)
            fd = boundary._orig["open"](path, flags, mode, dir_fd=dir_fd) if dir_fd is not None else (
                boundary._orig["open"](path, flags, mode))
            if target is not None:
                boundary.fds[fd] = target
            if creating:
                boundary.record("create", target)
            return fd

        def tracked_write(fd, data):
            target = boundary.path_of(fd)
            payload = data if isinstance(data, (bytes, bytearray, memoryview)) else bytes(data)
            if boundary.armed and boundary.covers(target) and boundary.cut is not None and boundary.when == "short":
                if boundary.next_n() == boundary.cut:
                    count = {"0": 0, "1": 1, "half": max(len(payload) // 2, 0)}[boundary.short]
                    if count:
                        boundary._orig["write"](fd, payload[:count])
                    boundary.points.append({
                        "n": boundary.next_n(), "operation": "write", "kind": _kind(target),
                        "path": str(target), "site": _product_frame(), "writing": True,
                        "length": len(payload), "short": count,
                        "command": getattr(boundary, "command", None),
                    })
                    boundary.hit = True
                    boundary.stop()
            boundary.maybe_before("write", target, writing=True, length=len(payload))
            written = boundary._orig["write"](fd, data)
            boundary.record("write", target, writing=True, length=len(payload))
            return written

        def tracked_replace(source, target, *args, **kwargs):
            dest = boundary.resolve(target, kwargs.get("dst_dir_fd"))
            boundary.maybe_before("rename", dest)
            result = boundary._orig["replace"](source, target, *args, **kwargs)
            boundary.record("rename", dest)
            return result

        def tracked_rename(source, target, *args, **kwargs):
            dest = boundary.resolve(target, kwargs.get("dst_dir_fd"))
            boundary.maybe_before("rename", dest)
            result = boundary._orig["rename"](source, target, *args, **kwargs)
            boundary.record("rename", dest)
            return result

        def tracked_unlink(path, *args, **kwargs):
            target = boundary.resolve(path, kwargs.get("dir_fd"))
            boundary.maybe_before("unlink", target)
            result = boundary._orig["unlink"](path, *args, **kwargs)
            boundary.record("unlink", target)
            return result

        def tracked_remove(path, *args, **kwargs):
            target = boundary.resolve(path, kwargs.get("dir_fd"))
            boundary.maybe_before("unlink", target)
            result = boundary._orig["remove"](path, *args, **kwargs)
            boundary.record("unlink", target)
            return result

        def tracked_fsync(fd):
            target = boundary.path_of(fd)
            directory = False
            if target is not None:
                try:
                    directory = Path(target).is_dir()
                except OSError:
                    directory = False
            operation = "sync_directory" if directory else "sync"
            boundary.maybe_before(operation, target)
            result = boundary._orig["fsync"](fd)
            boundary.record(operation, target)
            return result

        def tracked_mkdir(path, mode=0o777, *, dir_fd=None):
            target = boundary.resolve(path, dir_fd)
            boundary.maybe_before("mkdir", target)
            result = (boundary._orig["mkdir"](path, mode, dir_fd=dir_fd) if dir_fd is not None
                      else boundary._orig["mkdir"](path, mode))
            boundary.record("mkdir", target)
            return result

        def tracked_rmdir(path, *args, **kwargs):
            target = boundary.resolve(path, kwargs.get("dir_fd"))
            boundary.maybe_before("rmdir", target)
            result = boundary._orig["rmdir"](path, *args, **kwargs)
            boundary.record("rmdir", target)
            return result

        def tracked_close(fd):
            boundary.fds.pop(fd, None)
            return boundary._orig["close"](fd)

        def tracked_io_open(file, mode="r", *args, **kwargs):
            writing = any(flag in mode for flag in "wax+")
            target = None if isinstance(file, int) else file
            if writing:
                boundary.maybe_before("create", target)
            handle = boundary._orig["ioopen"](file, mode, *args, **kwargs)
            try:
                fd = handle.fileno()
            except (OSError, ValueError, AttributeError):
                fd = None
            if fd is not None and target is not None:
                boundary.fds[fd] = os.fspath(target)
            if writing:
                boundary.record("create", target)
            if writing or "r+" in mode:
                return WriteProxy(handle, boundary)
            return handle

        def tracked_fdopen(fd, *args, **kwargs):
            handle = boundary._orig["fdopen"](fd, *args, **kwargs)
            mode = args[0] if args else kwargs.get("mode", "r")
            if any(flag in mode for flag in "wax+") or "r+" in str(mode):
                return WriteProxy(handle, boundary)
            return handle

        os.open, os.write, os.replace = tracked_open, tracked_write, tracked_replace
        os.rename, os.unlink, os.remove = tracked_rename, tracked_unlink, tracked_remove
        os.fsync, os.mkdir, os.rmdir, os.close = tracked_fsync, tracked_mkdir, tracked_rmdir, tracked_close
        os.fdopen = tracked_fdopen
        io.open = tracked_io_open
        builtins.open = tracked_io_open

    def remove(self):
        if not self._orig:
            return
        os.open, os.write, os.replace = self._orig["open"], self._orig["write"], self._orig["replace"]
        os.rename, os.unlink, os.remove = self._orig["rename"], self._orig["unlink"], self._orig["remove"]
        os.fsync, os.mkdir, os.rmdir, os.close = (
            self._orig["fsync"], self._orig["mkdir"], self._orig["rmdir"], self._orig["close"])
        os.fdopen = self._orig["fdopen"]
        io.open = self._orig["ioopen"]
        builtins.open = self._orig["bopen"]
        self._orig = {}


class WriteProxy:
    """A writable handle whose bytes pass through the OS-boundary counter."""

    def __init__(self, handle, boundary):
        self._handle = handle
        self._boundary = boundary

    def write(self, data):
        boundary = self._boundary
        try:
            fd = self._handle.fileno()
        except (OSError, ValueError, AttributeError):
            return self._handle.write(data)
        target = boundary.path_of(fd)
        payload = data if isinstance(data, (bytes, bytearray, memoryview)) else str(data).encode()
        if not boundary.covers(target):
            return self._handle.write(data)
        if boundary.armed and boundary.cut is not None and boundary.when == "short":
            if boundary.next_n() == boundary.cut:
                count = {"0": 0, "1": 1, "half": max(len(payload) // 2, 0)}[boundary.short]
                if count:
                    self._handle.write(payload[:count])
                    self._handle.flush()
                boundary.points.append({
                    "n": boundary.next_n(), "operation": "write", "kind": _kind(target),
                    "path": str(target), "site": _product_frame(), "writing": True,
                    "length": len(payload), "short": count,
                    "command": getattr(boundary, "command", None),
                })
                boundary.hit = True
                boundary.stop()
        boundary.maybe_before("write", target, writing=True, length=len(payload))
        written = self._handle.write(data)
        boundary.record("write", target, writing=True, length=len(payload))
        return written

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *args):
        return self._handle.__exit__(*args)


class Life:
    """One installed root, driven through the same fixtures as cleanup advice."""

    def __init__(self, directory):
        self.directory = Path(directory)
        self.case = optin.InstalledPairingTests()
        self.case.directory = self.directory
        self.case.count = 0
        self.home_parent = self.directory / "Kim's fleet."
        self.home_parent.mkdir(mode=0o700)
        self.root, self.store = None, None
        self.backend = None
        self.pair_id = None
        self.opening = None
        self.command = None
        self.boundary = None
        self.snapshots = {}
        self.sidecar = self.directory / "store.pickle"

    def persist(self):
        return

    def restore(self):
        if self.backend is not None and self.root is not None:
            self.store = self.backend.store(self.root)
            if self.boundary is not None:
                self.wrap_store()

    def roots(self):
        home = self.root.tenant_home
        return (home / "cross", home / "cross-keystore", self.case.install / ".floati-install", self.case.units)

    def wrap_store(self):
        store = self.store
        boundary = self.boundary
        original = store.replace
        original_mark = store.mark_established

        def replace(slot, expected, successor, *, outcome=None):
            path = f"keystore:{slot}"
            if boundary.armed:
                boundary.store_seen += 1
            # Store points are recorded after the adapter's own file writes, so
            # a before-cut cannot use len(points)+1. Stop at the matching store
            # change instead, and leave OS before-cuts inside replace alone.
            if (boundary.armed and boundary.cut is not None and boundary.when == "before"
                    and boundary.cut_operation == "store"
                    and boundary.store_index == boundary.store_seen):
                boundary.points.append({
                    "n": boundary.cut, "operation": "store", "kind": slot,
                    "path": path, "site": _product_frame(), "writing": True, "length": None,
                    "command": getattr(boundary, "command", None),
                })
                boundary.hit = True
                boundary.stop()
            result = original(slot, expected, successor)
            self.persist()
            if boundary.armed:
                boundary.points.append({
                    "n": boundary.next_n(), "operation": "store", "kind": slot,
                    "path": path, "site": _product_frame(), "writing": True, "length": None,
                    "command": getattr(boundary, "command", None),
                })
                if (boundary.cut is not None and boundary.when in {"after", "short"}
                        and boundary.points[-1]["n"] == boundary.cut):
                    boundary.hit = True
                    boundary.stop()
            return result

        def mark_established(root):
            path = "keystore:provenance"
            if boundary.armed:
                boundary.store_seen += 1
            if (boundary.armed and boundary.cut is not None and boundary.when == "before"
                    and boundary.cut_operation == "store"
                    and boundary.store_index == boundary.store_seen):
                boundary.points.append({
                    "n": boundary.cut, "operation": "store", "kind": "provenance",
                    "path": path, "site": _product_frame(), "writing": True, "length": None,
                    "command": getattr(boundary, "command", None),
                })
                boundary.hit = True
                boundary.stop()
            result = original_mark(root)
            self.persist()
            if boundary.armed:
                boundary.points.append({
                    "n": boundary.next_n(), "operation": "store", "kind": "provenance",
                    "path": path, "site": _product_frame(), "writing": True, "length": None,
                    "command": getattr(boundary, "command", None),
                })
                if (boundary.cut is not None and boundary.when in {"after", "short"}
                        and boundary.points[-1]["n"] == boundary.cut):
                    boundary.hit = True
                    boundary.stop()
            return result

        store.replace = replace
        store.mark_established = mark_established

    def prepare(self):
        from floati.root import FloatiRoot

        path = self.home_parent / "fleet"
        path.mkdir(mode=0o700)
        self.root = FloatiRoot.open_direct_home(path)
        self.case.install = self.directory / "install"
        (self.case.install / ".floati-install").mkdir(mode=0o700, parents=True)
        self.case.units = self.directory / "units"
        self.backend = optin.FixtureBackend(self.directory)
        self.store = self.backend.store(self.root)
        self.stream_owner = object()
        self.persist()

    def cli(self, *args):
        from floati import cross_keystore, cross_optin

        out = StringIO()
        repair = args[:2] == ("status", "--repair")
        patches = [
            self.case.backend(self.root, self.store),
            patch.object(cross_optin, "confirm", return_value=True),
            patch("floati.cross_installed.tcp_listeners_absent", return_value=True),
        ]
        if repair:
            patches.extend([
                patch.object(cross_keystore.SecretServiceStore, "probe", return_value=self.store),
                patch.object(cross_keystore.KeychainStore, "probe", return_value=self.store),
                patch.object(cross_keystore, "_trusted_client",
                             side_effect=lambda path, *_: path == self.backend.helper),
                patch.object(self.store, "noninteractive", "fixture"),
            ])
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(redirect_stdout(out))
            stack.enter_context(redirect_stderr(StringIO()))
            try:
                code = main(["cross", *args, "--root", str(self.root.tenant_home)])
            except (OSError, FloatiError, ProtocolRefusal) as exc:
                return 35, {"code": getattr(exc, "code", type(exc).__name__), "detail": str(exc)}
        text = out.getvalue()
        if not text:
            evidence = {}
        else:
            evidence = json.loads(text)["evidence"]
        if repair and code == 20 and evidence.get("code") == "cross_key_store_unavailable":
            # The fixture store was patched in. A torn store after interruption
            # is a failed way out, not a missing harness stand-in.
            evidence = dict(evidence, repair_reached=True)
        return code, evidence

    def journal(self):
        from floati import cross_optin

        _, enable_inventory = cross_optin._journal(
            self.root, self.store, self.case.installed(self.store, self.root), approve=lambda *_: False)
        from floati.cross_pair_material import InstalledPairMaterial

        material = InstalledPairMaterial(self.root, self.store)
        journal = CrossJournal.for_root(
            self.root, provenance=self.store, anchor_store=self.store.anchor, quota_store=self.store.quota,
            enable_inventory=enable_inventory, enable_approval=lambda *_: False,
            prove_pair_material=lambda record, *, phase: material.prove(record, phase=phase),
            authorize_local_send=lambda *_: True,
            authenticate_open=lambda proof, handle: handle is self.stream_owner,
            verify_endpoint=lambda *_: "stdio",
        )
        material.journal = journal
        return journal

    def services(self):
        from floati.cross_pair_services import InstalledPairServices

        return InstalledPairServices(self.root, self.store, self.case.installed(self.store, self.root))

    def window(self):
        import socket
        from time import monotonic
        from floati.cross_pair_adapter import PairWindow

        services = self.services()
        backend = services.pair_backend(self.root)
        backend.root = str(self.root.path)
        backend.verify_terminal = lambda: None
        with backend.exclusive():
            opening = backend.open("S")
            self.opening = opening
            path = services.window_path(opening)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
                listener.bind(str(path))
                path.chmod(0o600)
                listener.listen(1)
                with services.publish_window(opening, PairWindow.capture(path, monotonic() + 20), listener):
                    if not (self.root.tenant_home / "cross" / "pair-window").exists():
                        raise ProtocolRefusal("cross_pairing_window_missing", "pair window was not published")
            backend.finish(opening)

    def channel(self):
        from floati.cross_channel import KEY, channel_directory

        directory = channel_directory(self.root.tenant_home / "cross", create=True)
        if directory is None or not (self.root.tenant_home / "cross" / KEY).exists():
            raise ProtocolRefusal("cross_channel_unavailable", "channel token was not written")

    def endpoint(self):
        import subprocess
        import sys
        from floati.quiet_window import NativeHost

        # A separate interpreter registers and exits, so the record is inert
        # before disable and a forked sweep child does not nest another fork.
        watched = self.boundary is not None and self.boundary.armed
        helper = (
            "import os,sys,json; from pathlib import Path;"
            "sys.path.insert(0,'.');"
            "from floati.quiet_window import NativeHost;"
            "from floati.cross_authority import Capability;"
            "from floati.root import FloatiRoot;"
            "from tests.cross_always_off import Life, watching;"
            "from tests import test_cross_optin as optin;"
            f"life=Life.__new__(Life);"
            f"life.directory=Path({str(self.directory)!r});"
            "life.case=optin.InstalledPairingTests();"
            "life.case.directory=life.directory; life.case.count=0;"
            "life.case.install=life.directory/'install'; life.case.units=life.directory/'units';"
            f"life.root=FloatiRoot.open_direct_home({str(self.root.tenant_home)!r});"
            "life.backend=optin.FixtureBackend.__new__(optin.FixtureBackend);"
            "life.backend.path=life.directory/'backend';"
            "life.backend.helper=life.directory/'fixture-secret-client';"
            "life.store=life.backend.store(life.root);"
            "life.stream_owner=object(); life.boundary=None; life.persist=lambda: None;"
            "token=NativeHost().identity(os.getpid());"
            + (
                "opts=json.loads(sys.argv[1]);"
                "watching_opts=dict(cut=opts['cut'], when=opts['when'], cause=opts['cause'],"
                " short=opts['short'], cut_operation=opts['cut_operation'],"
                " store_index=opts['store_index'], start=opts['start'], store_seen=opts['store_seen']);"
                "\nwith watching(life, **watching_opts) as boundary:\n"
                "    boundary.command='endpoint'\n"
                "    life.command='endpoint'\n"
                "    life.journal().register_stdio(Capability('I', verb='endpoint_start'), token, owner=object())\n"
                "    Path(opts['out']).write_text(json.dumps({'points': boundary.points, 'hit': boundary.hit, 'store_seen': boundary.store_seen}))\n"
                if watched else
                "life.journal().register_stdio(Capability('I', verb='endpoint_start'), token, owner=object())"
            )
        )
        out = self.directory / "endpoint-watch.json"
        if out.exists():
            out.unlink()
        argv = [sys.executable, "-B", "-c", helper]
        if watched:
            argv.append(json.dumps({
                "cut": self.boundary.cut, "when": self.boundary.when, "cause": self.boundary.cause,
                "short": self.boundary.short, "cut_operation": self.boundary.cut_operation,
                "store_index": self.boundary.store_index,
                "start": self.boundary.start + len(self.boundary.points),
                "store_seen": self.boundary.store_seen, "out": str(out),
            }))
        result = subprocess.run(argv, cwd=os.getcwd(), capture_output=True, text=True)
        if watched and result.returncode < 0 and self.boundary.cause == "kill":
            self.boundary.hit = True
            os.kill(os.getpid(), signal.SIGKILL)
            raise Interrupted("killed")
        if watched and out.exists():
            payload = json.loads(out.read_text())
            self.boundary.points.extend(payload["points"])
            self.boundary.store_seen = payload.get("store_seen", self.boundary.store_seen)
            if payload.get("hit"):
                self.boundary.hit = True
                self.boundary.stop()
        if result.returncode != 0:
            if watched and self.boundary.cause == "full":
                self.boundary.hit = True
                raise OSError(errno.ENOSPC, "injected full disk")
            raise ProtocolRefusal("cross_endpoint_unproved", result.stderr[-400:] or "endpoint helper failed")

    def pair(self):
        from hashlib import sha256
        from secrets import token_hex
        from floati.cross_pair_codes import grant_panel_digest
        from floati.cross_pair_storage import PairBinding, PairEffects, PairGate
        from floati.cross_gate import GateOwner

        services = self.services()
        backend = services.pair_backend(self.root)
        backend.root = str(self.root.path)
        backend.verify_terminal = lambda: None
        backend.label = "peer"
        with backend.exclusive():
            opening = backend.open("S")
            self.opening = opening
            leaf = backend.stage(opening)
            pair_id = token_hex(16)
            self.pair_id = pair_id
            record = dict(
                opening.scope(), schema_version=2, kind="cross_pair_active",
                id=f"cross-pair-active-{pair_id}", opening_id=opening.opening_id,
                ceremony_id=token_hex(16), pair_id=pair_id, role=opening.role, label="peer",
                local_der_sha256=sha256(leaf).hexdigest(), peer_der=b"peer leaf".hex(),
                peer_sha256=sha256(b"peer leaf").hexdigest(),
                peer_descriptor=dict(v=5, enable_id="bb" * 16, salt="a" * 32, label_hint="peer",
                                     lan=[], ssh_launcher=""),
                policy=19, allowlist=[], wake_list=[], transcript_receipt_digest="b" * 64,
                human_act=dict(channel="controlling_terminal", rendered_digest="c" * 64),
                transport={"name": "ssh", "mode": "relay"},
            )
            record["human_act"]["rendered_digest"] = grant_panel_digest(
                opening.role, record["transcript_receipt_digest"], [], [])
            owner = GateOwner(backend.journal.pair_journal_id(), opening.enable_id,
                              opening.enable_generation, opening.token, pair_id)
            binding = PairBinding.from_record(owner, record)
            effects = PairEffects(PairGate(backend.journal.storage), backend.resources)
            gate_root = bytes(32)

            def prepare(_candidate):
                effects.prepare(binding, leaf, gate_root)

            result = backend.journal.activate_pair(opening.capability(), record, prepare=prepare)
            if result.status != "committed":
                raise ProtocolRefusal(result.code or "activate_failed", "pair activation failed")
            backend.record = record
            backend.leaf = backend.leaf
            backend.finish(opening)

    def message(self, direction):
        from floati.cross_coordinates import envelope_id, inbound_id
        from floati.cross_delivery import sender_receipt

        journal = self.journal()
        pair = self.pair_id
        start = next(row for row in journal.read_committed(require_settled=True).records
                     if row.get("phase") == "enable_started")
        if direction == "send":
            fields = {
                "v": 5, "kind": "message", "message_class": "normal", "pair_id": pair,
                "direction": "S-to-T", "sender_node": "local", "recipient_node": "peer",
                "repo": None, "sha": None, "doc": None, "note": "hello", "reply_to": None,
            }
            result = journal.allocate_outbound(
                Capability("L", pair, verb="send"), "out-1",
                {"verb": "send", "envelope_fields": fields}, "2026-01-01T00:00:00.000Z")
            if result.status not in {"committed", "existing"}:
                raise ProtocolRefusal(result.code or "send_failed", "outbound allocation failed")
            return
        wire = envelope_id(pair, "T-to-S", 1)
        scope = dict(enable_id=start["enable_id"], enable_generation=start["enable_generation"],
                     pair_id=pair, direction="T-to-S", delivery_seq=1, envelope_digest="1" * 64)
        receipt, digest = sender_receipt(scope, {"refused": {"code": "cross_node_not_allowed"}})
        record = dict(
            schema_version=1, kind="remote_inbound",
            id=inbound_id(start["enable_id"], pair, "T-to-S", 1),
            envelope_id=wire, receipt_id=receipt["receipt_id"], receipt_digest=digest,
            receipt_body=receipt, ingress_budget=[1700000000000, 18000],
            recipient="local", local_message_id=inbound_id(start["enable_id"], pair, "T-to-S", 1),
            **scope,
        )
        activation = journal.lookup_pair(pair)["activation"]
        owner = self.stream_owner
        live = journal.open_authenticated(dict(
            schema_version=1, kind="remote_session_opened", id="session-in-1", pair_id=pair,
            direction="T-to-S", stream_id="ab" * 16, enable_id=start["enable_id"],
            enable_generation=start["enable_generation"], local_side="listener",
            peer_der_sha256=activation["peer_sha256"], gate_counter=1, owner_id="fixture-listener",
        ), owner)
        result = journal.append(live.capability("envelope"), record)
        if result.status not in {"committed", "existing"}:
            raise ProtocolRefusal(result.code or "receive_failed", "inbound append failed")

    def compact(self):
        journal = self.journal()
        openings = JournalOpenings(journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        journal.compact(Capability("L", verb="compact"))

    def step(self, name):
        self.command = name
        if self.boundary is not None:
            self.boundary.command = name
        if name == "enable":
            code, evidence = self.cli("enable")
            if code != 0:
                raise ProtocolRefusal(evidence.get("code", "enable_failed"), str(evidence))
        elif name == "window":
            self.window()
        elif name == "channel":
            self.channel()
        elif name == "endpoint":
            self.endpoint()
        elif name == "pair":
            self.pair()
        elif name == "send":
            self.message("send")
        elif name == "receive":
            self.message("receive")
        elif name == "unpair":
            code, evidence = self.cli("unpair", "--pair-id", self.pair_id)
            if code != 0:
                raise ProtocolRefusal(evidence.get("code", "unpair_failed"), str(evidence))
        elif name == "compact":
            self.compact()
        elif name == "disable":
            code, evidence = self.cli("disable")
            if code != 0:
                raise ProtocolRefusal(evidence.get("code", "disable_failed"), str(evidence))
        else:
            raise ValueError(name)

    def run_life(self):
        for name in LIFE:
            self.step(name)
        return list(LIFE)

    def leftover(self, final):
        home = self.root.tenant_home / "cross"
        leftovers = []
        if final == "enable":
            return leftovers
        if final in {"disable", "unpair"}:
            pairs = home / "pairs"
            if pairs.is_dir():
                leftovers.extend(f"folder:{path.name}" for path in pairs.iterdir())
            staging = home / "staging"
            if staging.is_dir():
                leftovers.extend(f"staging:{path.name}" for path in staging.iterdir())
            if (home / "gate-state").exists() and final == "disable":
                leftovers.append("gate:gate-state")
            for slot in self.store.kept_slots():
                if str(slot).startswith("pair/"):
                    leftovers.append(f"key:{slot}")
            if final == "disable" and self.store.observe("anchor").outcome is not ReadOutcome.CONFIRMED_ABSENT:
                leftovers.append("key:anchor")
        return leftovers

    def completed(self, command, code, evidence):
        if code != 0:
            return False
        if command == "enable":
            return evidence.get("state") == "enabled"
        if command == "disable":
            return evidence.get("state") == "complete"
        if command == "unpair":
            return evidence.get("state") in {"revoked", "complete", None} or "pair_id" in evidence
        if command == "status":
            return True
        return code == 0

    def attempt(self, attempts, way, command, runner):
        try:
            code, evidence = runner()
        except HarnessIncomplete:
            raise
        except (OSError, FloatiError, ProtocolRefusal, Interrupted, AssertionError) as exc:
            code, evidence = 35, {"code": getattr(exc, "code", type(exc).__name__), "state": None}
        if command in {"enable", "enable --resume"}:
            leftover = self.leftover("enable")
        elif command == "unpair":
            leftover = self.leftover("unpair")
        else:
            leftover = self.leftover("disable")
        attempts.append({
            "way": way, "command": command, "exit": code,
            "state": evidence.get("state"), "code": evidence.get("code"),
            "leftover": leftover,
        })
        return code, evidence, leftover

    def recover(self, interrupted):
        """Retry, resume an interrupted enable, disable, then repair and disable."""
        if self.pair_id is None:
            pairs = self.root.tenant_home / "cross" / "pairs"
            if pairs.is_dir():
                names = [path.name for path in pairs.iterdir() if path.is_dir()]
                if len(names) == 1:
                    self.pair_id = names[0]
            if self.pair_id is None:
                try:
                    rows = self.journal().inspect_disk().records
                    active = [row["pair_id"] for row in rows if row.get("kind") == "cross_pair_active"]
                    if active:
                        self.pair_id = active[-1]
                except (OSError, FloatiError, ProtocolRefusal):
                    pass
        attempts = []
        if interrupted == "enable":
            code, evidence, leftover = self.attempt(
                attempts, "retry", "enable", lambda: self.cli("enable"))
            if self.completed("enable", code, evidence):
                return "retry", attempts, leftover
            code, evidence, leftover = self.attempt(
                attempts, "resume", "enable --resume", lambda: self.cli("enable", "--resume"))
            if self.completed("enable", code, evidence):
                return "resume", attempts, leftover
        elif interrupted == "unpair":
            if not self.pair_id:
                attempts.append({
                    "way": "retry", "command": "unpair", "exit": 35,
                    "state": None, "code": "pair_id_unknown", "leftover": self.leftover("unpair"),
                })
            else:
                code, evidence, leftover = self.attempt(
                    attempts, "retry", "unpair",
                    lambda: self.cli("unpair", "--pair-id", self.pair_id))
                if self.completed("unpair", code, evidence) and not leftover:
                    return "retry", attempts, leftover
        elif interrupted == "disable":
            code, evidence, leftover = self.attempt(
                attempts, "retry", "disable", lambda: self.cli("disable"))
            if self.completed("disable", code, evidence) and not leftover:
                return "retry", attempts, leftover
        else:
            def retry_step():
                self.step(interrupted)
                return 0, {"state": "complete"}
            code, evidence, leftover = self.attempt(attempts, "retry", interrupted, retry_step)
            if code == 0:
                return "retry", attempts, leftover

        code, evidence, leftover = self.attempt(
            attempts, "disable", "disable", lambda: self.cli("disable"))
        if self.completed("disable", code, evidence) and not leftover:
            return "disable", attempts, leftover

        repair_code, repair, _ = self.attempt(
            attempts, "repair", "status --repair", lambda: self.cli("status", "--repair"))
        code, evidence, leftover = self.attempt(
            attempts, "repair-disable", "disable", lambda: self.cli("disable"))
        if self.completed("disable", code, evidence) and not leftover:
            return "repair", attempts, leftover
        return "stuck", attempts, leftover

    def enable_again(self):
        code, evidence = self.cli("enable")
        return {"exit": code, "state": evidence.get("state"), "code": evidence.get("code"),
                "ok": self.completed("enable", code, evidence)}


@contextmanager
def watching(life, **options):
    boundary = Boundary(life.roots(), persist=life.persist, **options)
    life.boundary = boundary
    life.wrap_store()
    original_fsync = Storage.fsync_call
    Storage.fsync_call = staticmethod(os.fsync)
    boundary.install()
    Storage.fsync_call = staticmethod(os.fsync)
    boundary.armed = True
    try:
        yield boundary
    finally:
        boundary.armed = False
        boundary.remove()
        Storage.fsync_call = original_fsync


def fresh(directory):
    life = Life(directory)
    life.prepare()
    return life


def trace_life(directory):
    life = fresh(directory)
    with watching(life) as boundary:
        errors = []
        try:
            life.run_life()
        except Exception as exc:
            errors.append(f"{life.command}: {type(exc).__name__}: {exc}")
        return boundary.points, errors, life


def expand(points):
    cases = []
    seen = {}
    store_index = 0
    for point in points:
        key = (point.get("command"), point["operation"], point["kind"])
        seen[key] = seen.get(key, 0) + 1
        occurrence = seen[key]
        if point["operation"] == "store":
            store_index += 1
            point_store = store_index
        else:
            point_store = None
        for when in ("before", "after"):
            for cause in ("kill", "full"):
                cases.append({
                    "n": point["n"], "when": when, "cause": cause, "short": None,
                    "command": point.get("command"), "operation": point["operation"],
                    "kind": point["kind"], "site": point["site"], "occurrence": occurrence,
                    "store_index": point_store,
                })
        if point["operation"] == "write":
            for short in ("0", "1", "half"):
                for cause in ("kill", "full"):
                    cases.append({
                        "n": point["n"], "when": "short", "cause": cause, "short": short,
                        "command": point.get("command"), "operation": point["operation"],
                        "kind": point["kind"], "site": point["site"], "occurrence": occurrence,
                        "store_index": None,
                    })
    return cases


def run_controls():
    """One harmless interruption and one root broken by hand."""
    from tempfile import TemporaryDirectory

    harmless = None
    with TemporaryDirectory(dir=REAL_TEMP_ROOT) as directory:
        life = fresh(directory)
        code, evidence = life.cli("enable")
        if not life.completed("enable", code, evidence):
            raise HarnessIncomplete("control enable failed")
        status_code, status = life.cli("status")
        way, attempts, leftover = life.recover("disable")
        harmless = {"result": "pass" if way != "stuck" else "stuck", "way": way,
                    "status": status_code, "attempts": attempts, "leftover": leftover}
    broken = None
    with TemporaryDirectory(dir=REAL_TEMP_ROOT) as directory:
        life = fresh(directory)
        code, evidence = life.cli("enable")
        if not life.completed("enable", code, evidence):
            raise HarnessIncomplete("control enable failed")
        (life.root.tenant_home / "cross" / "journal.commit").write_bytes(b"broken")
        way, attempts, leftover = life.recover("disable")
        broken = {"result": "stuck" if way == "stuck" else "pass", "way": way,
                  "attempts": attempts, "leftover": leftover}
    if harmless["result"] != "pass" or broken["result"] != "stuck":
        raise HarnessIncomplete(f"controls failed: {harmless} {broken}")
    return {"harmless": harmless, "broken": broken}


def run_case(directory, case):
    """Replay the life, interrupt once, then try the person's three ways out."""
    life = fresh(directory)
    options = dict(cut=case["n"], when=case["when"], cause=case["cause"], short=case["short"],
                   cut_operation=case.get("operation"), store_index=case.get("store_index"))
    skipped = None
    if case["cause"] == "kill":
        pid = os.fork()
        if pid == 0:
            try:
                with watching(life, **options) as boundary:
                    try:
                        life.run_life()
                    except (Interrupted, OSError, FloatiError, ProtocolRefusal, AssertionError):
                        pass
                    if not boundary.hit:
                        os._exit(4)
            finally:
                os._exit(0)
        _, status = os.waitpid(pid, 0)
        life.restore()
        if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 4:
            skipped = "cut-not-reached"
        elif not (os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL):
            skipped = "kill-missed"
    else:
        with watching(life, **options) as boundary:
            try:
                life.run_life()
            except (OSError, FloatiError, ProtocolRefusal, Interrupted, AssertionError):
                pass
            if not boundary.hit:
                skipped = "cut-not-reached"
        life.persist()
    if skipped:
        return {"result": "skipped", "way": skipped, "attempts": [], "leftover": [], **case}
    try:
        way, attempts, leftover = life.recover(case["command"] or "disable")
        enable_again = None
        if way != "stuck":
            for turn in (("disable",), ("status", "--repair"), ("disable",)):  # The same ways out as any other stop.
                code, evidence = life.cli(*turn)
                attempts.append({
                    "way": "enable-again-disable", "command": " ".join(turn), "exit": code,
                    "state": evidence.get("state"), "code": evidence.get("code"),
                    "leftover": life.leftover("disable"),
                })
                if turn == ("disable",) and life.completed("disable", code, evidence):
                    enable_again = life.enable_again()
                    break
            if not (enable_again and enable_again.get("ok")):
                way = "stuck"
        refusal = next((item.get("code") for item in reversed(attempts) if item.get("code")), None)
    except HarnessIncomplete:
        raise
    except (OSError, FloatiError, ProtocolRefusal, Interrupted, AssertionError) as exc:
        way, attempts, leftover, enable_again, refusal = (
            "stuck", [{"way": "recover", "command": type(exc).__name__, "exit": 35,
                       "state": None, "code": str(exc), "leftover": ["recover-crash"]}],
            ["recover-crash"], None, type(exc).__name__)
    result = "stuck" if way == "stuck" else "pass"
    return {"result": result, "way": way, "attempts": attempts, "leftover": leftover,
            "enable_again": enable_again, "refusal": refusal, **case}
