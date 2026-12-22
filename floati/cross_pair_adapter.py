"""Attended pairing transport and the local window provider seam."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from ipaddress import ip_address
import json
from math import isfinite
import os
from pathlib import Path
import socket
import stat
import struct
import sys
from time import monotonic

from .cross_attended import endpoint_refusal
from .cross_dial import DirectBind, DirectTarget, SshRelay, SshTarget, missing_grant, selected_target
from .cross_lan_tls import LanPairChannel, SshPairChannel, remaining
from .cross_pair import Pairing
from .cross_pair_codes import canonical, sorted_grant
from .cross_pair_surface import TerminalSurface
from .errors import ProtocolRefusal
from .inbound_hold import _seat_context, _terminal
from .root import FloatiRoot
from .registry import Registry


def _path_identity(path):
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise endpoint_refusal()
    parent = path.parent.stat()
    info = path.lstat()
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077
        or not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600):
        raise endpoint_refusal()
    return parent.st_dev, parent.st_ino, info.st_dev, info.st_ino


@dataclass(frozen=True)
class PairWindow:
    path: Path
    deadline: float
    identity: tuple

    @classmethod
    def capture(cls, path, deadline):
        try:
            path = Path(path)
            if not isfinite(deadline) or deadline <= monotonic():
                raise endpoint_refusal()
            return cls(path, deadline, _path_identity(path))
        except (OSError, ValueError) as exc:
            raise endpoint_refusal() from exc

    def require_path(self):
        if _path_identity(self.path) != self.identity:
            raise endpoint_refusal()


def peer_process(stream):
    """The pid the OS recorded for the connected AF_UNIX peer, or None where it records none."""
    if stream.family != socket.AF_UNIX:
        return None
    if sys.platform == "linux":
        size = struct.calcsize("3i")
        return struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[0]
    if sys.platform == "darwin":
        # SOL_LOCAL is 0 and LOCAL_PEERPID is 2 in <sys/un.h>; Python names neither.
        return stream.getsockopt(0, 2)
    return None


def peer_user(stream):
    """The uid the OS recorded for the connected AF_UNIX peer, or None where it records none."""
    if stream.family != socket.AF_UNIX:
        return None
    if sys.platform == "linux":
        size = struct.calcsize("3i")
        return struct.unpack("3i", stream.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, size))[1]
    if sys.platform == "darwin":
        # SOL_LOCAL 0, LOCAL_PEERCRED 1: struct xucred {u_int cr_version; uid_t cr_uid; ...}.
        return struct.unpack_from("=II", stream.getsockopt(0, 1, 76))[1]
    return None


@contextmanager
def open_pair_window(current, verify):
    """Only local configured state and OS owner evidence can select the stream.

    The provider resolves the settled enable and exact live opening in current().
    It must verify the live process, token and endpoint again in verify(), using
    OS peer evidence on the connected descriptor when supplied.
    """
    with ExitStack() as stack:
        try:
            window = current()
            if type(window) is not PairWindow or not isfinite(window.deadline):
                raise endpoint_refusal()
            remaining(window.deadline)
            window.require_path()
            if verify(window, None) is not True:
                raise endpoint_refusal()
            stream = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            stream.settimeout(remaining(window.deadline))
            stream.connect(str(window.path))
            if stream.getpeername() != str(window.path) or verify(window, stream) is not True:
                raise endpoint_refusal()
            remaining(window.deadline)
        except (OSError, ValueError) as exc:
            raise endpoint_refusal() from exc
        yield stream, window.deadline


def _numeric_endpoint(selected):
    host = selected.host.removeprefix("[").removesuffix("]")
    try:
        address = ip_address(host)
        if address.is_unspecified or getattr(address, "ipv4_mapped", None) is not None:
            raise ValueError
        family, _, _, _, endpoint = socket.getaddrinfo(
            host, selected.port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST,
        )[0]
        return family, endpoint
    except (ValueError, OSError):
        raise ProtocolRefusal("cross_pair_address_unqualified",
                              "Choose a concrete numeric LAN or VPN address for this pairing route.") from None


class OwnedPairChannel(LanPairChannel):
    def close(self):
        try:
            super().close()
        finally:
            self.ownership.close()


class PairConnection:
    def __init__(self, backend, surface, services, role, selection, expires):
        self.backend = backend
        self.surface = surface
        self.services = services
        self.role = role
        self.selection = canonical(selection)
        self.expires = expires
        self.used = False

    def _current(self, opening, selection):
        self.backend.require_live(opening)
        self.surface.require_selection(self.role, selection)
        self.services.require_opening(opening)

    def connect(self, selected, deadline):
        selection = json.loads(self.selection)
        opening = self.backend.opening
        if self.used or opening is None or opening.role != self.role or selected_target(selection, self.role) != selected:
            raise missing_grant()
        self.used = True
        self._current(opening, selection)
        deadline = min(deadline, self.expires)
        remaining(deadline)
        runtime = self.services.tls_runtime
        runtime.require()
        leaf = self.backend.leaf
        if leaf is None:
            raise endpoint_refusal()
        if isinstance(selected, SshTarget):
            process = self.services.open_ssh(selected, bootstrap=True)
            channel = SshPairChannel(process, leaf.certificate, leaf.key, runtime, password=leaf.password)
        else:
            if isinstance(selected, DirectBind):
                stream = self._accept_direct(opening, selected, deadline)
            elif isinstance(selected, DirectTarget):
                stream = self._dial_direct(opening, selected, deadline)
            elif isinstance(selected, SshRelay):
                stream = self._accept_window(opening, deadline)
            else:
                raise missing_grant()
            try:
                with ExitStack() as ownership:
                    ownership.enter_context(self.services.own_pair_carrier(opening, stream))
                    channel = OwnedPairChannel(stream, self.role, leaf.certificate, leaf.key, runtime,
                                               password=leaf.password)
                    channel.ownership = ownership.pop_all()
            except BaseException:
                stream.close()
                raise
        try:
            self._current(opening, selection)
            remaining(deadline)
        except BaseException:
            channel.close()
            raise
        self.backend.stream = channel
        return channel

    def _accept_direct(self, opening, selected, deadline):
        family, address = _numeric_endpoint(selected)
        with socket.socket(family, socket.SOCK_STREAM) as listener:
            stream = None
            try:
                with self.services.own_pair_carrier(opening, listener):
                    listener.bind(address)
                    listener.listen(1)
                    self.surface.show_wait(listener.getsockname(), deadline)
                    listener.settimeout(remaining(deadline))
                    stream, _ = listener.accept()
                return stream
            except BaseException:
                if stream is not None:
                    stream.close()
                raise

    def _dial_direct(self, opening, selected, deadline):
        family, address = _numeric_endpoint(selected)
        stream = socket.socket(family, socket.SOCK_STREAM)
        try:
            with self.services.own_pair_carrier(opening, stream):
                stream.settimeout(remaining(deadline))
                stream.connect(address)
            return stream
        except BaseException:
            stream.close()
            raise

    def _accept_window(self, opening, deadline):
        path = Path(self.services.window_path(opening))
        if not path.is_absolute() or path.parent.resolve() != path.parent:
            raise endpoint_refusal()
        parent = path.parent.stat()
        if parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise endpoint_refusal()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            window = stream = None
            try:
                with self.services.own_pair_carrier(opening, listener):
                    listener.bind(str(path))
                    path.chmod(0o600)
                    window = PairWindow.capture(path, self.expires)
                    listener.listen(1)
                    with self.services.publish_window(opening, window, listener):
                        listener.settimeout(remaining(deadline))
                        self.surface.show_wait(None, deadline)
                        stream, _ = listener.accept()
                        self.services.require_relay(opening, stream)
                        remaining(deadline)
                return stream
            except BaseException:
                if stream is not None:
                    stream.close()
                raise
            finally:
                if window is not None:
                    try:
                        window.require_path()
                        path.unlink()
                    except (FileNotFoundError, ProtocolRefusal):
                        # A disappeared or foreign path is outside this attempt's custody.
                        pass


def run_attended(root, services, *, role, selection, label, label_hint, allowlist=(), wake_list=()):
    """Drive one ceremony from a local provider selected by the installed command."""
    selection = json.loads(canonical(selection))
    selected_target(selection, role)
    allowlist, wake_list = sorted_grant(allowlist, wake_list)

    def qualify():
        return (_seat_context(root, Path.cwd().resolve()) is None
                and set(allowlist + wake_list) <= set(Registry(root).active_node_ids())
                and services.qualify_terminal(descriptor, role, dict(selection)) is True)

    if _seat_context(root, Path.cwd().resolve()) is not None:
        raise ProtocolRefusal("cross_human_act_unavailable", "Run pairing outside an agent workspace.")
    descriptor = _terminal()
    try:
        surface = TerminalSurface(descriptor, qualify)
        surface.require_current()
        backend = services.pair_backend(root)
        backend.label = label
        backend.root = str(root.path)
        backend.verify_terminal = lambda: surface.require_selection(role, selection)
        expires = monotonic() + 600
        connection = PairConnection(backend, surface, services, role, selection, expires)
        return Pairing(backend).run(role, surface, connection.connect, label=label, address="", label_hint=label_hint,
                                    allowlist=allowlist, wake_list=wake_list, ssh_launcher=services.ssh_launcher,
                                    transport=selection, expires=expires)
    finally:
        os.close(descriptor)


def register_attended(verbs):
    for verb, role in (("show", "S"), ("join", "T")):
        command = verbs.add_parser(verb, floati_mcp_exposure="never")
        command.add_argument("--root", required=True, metavar="ROOT")
        command.add_argument("--label", default="peer")
        command.add_argument("--allow", action="append", default=[])
        command.add_argument("--wake", action="append", default=[])
        route = command.add_mutually_exclusive_group(required=True)
        route.add_argument("--address")
        if role == "S":
            route.add_argument("--ssh-relay", action="store_true")
        else:
            route.add_argument("--ssh-host")
            command.add_argument("--ssh-port", type=int)
            command.add_argument("--ssh-user")
            command.add_argument("--ssh-launcher")
            command.add_argument("--ssh-alias")
        command.set_defaults(handler=_run_installed, pair_role=role)


def _person_selection(args):
    if args.pair_role == "S":
        return {"name": "ssh", "mode": "relay"} if args.ssh_relay else {"name": "direct", "address": args.address}
    ssh_fields = (args.ssh_user, args.ssh_launcher, args.ssh_port, args.ssh_alias)
    if args.address is not None:
        if any(value is not None for value in ssh_fields):
            raise missing_grant()
        return {"name": "direct", "address": args.address}
    selection = {"name": "ssh", "mode": "strict", "host": args.ssh_host, "user": args.ssh_user,
                 "port": 22 if args.ssh_port is None else args.ssh_port, "launcher": args.ssh_launcher}
    if args.ssh_alias is not None:
        selection.update(mode="delegated", alias=args.ssh_alias)
    return selection


def open_pair_services(root):
    """Installed provider for local qualification, custody and ownership, only past `open_backend`."""
    from .cross_optin import _plan, open_backend
    from .cross_pair_services import InstalledPairServices

    store, effects = open_backend(root, _plan(root)["store"])
    return InstalledPairServices(root, store, effects)


def _run_installed(args):
    root = FloatiRoot.open_direct_home(args.root)
    selection = _person_selection(args)
    target = selected_target(selection, args.pair_role)
    services = open_pair_services(root)
    if isinstance(target, SshTarget):
        from .cross_ssh import _SSH_EXECUTABLE, UNQUALIFIED
        from .cross_ssh_producer import dial_remedy
        from .cross_ssh_qualification import qualified

        if not qualified(services.metadata, _SSH_EXECUTABLE, target, True):
            raise ProtocolRefusal("cross_runtime_unsupported", UNQUALIFIED, dial_remedy(root))
    result = run_attended(root, services, role=args.pair_role, selection=selection,
                          label=args.label, label_hint=args.label, allowlist=args.allow, wake_list=args.wake)
    evidence = {"state": result.state, "pair_id": result.pair_id}
    if result.diagnostic is not None:
        evidence["diagnostic"] = result.diagnostic.record()
    if result.peer_reported_commit:
        evidence["peer_reported_commit"] = True
    if result.state == "unknown":
        return "degraded", evidence, 35
    return "ok", evidence, 0
