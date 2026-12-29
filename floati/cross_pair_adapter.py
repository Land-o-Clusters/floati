"""Attended pairing transport and the local window provider seam."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address
import json
from math import isfinite
import os
from pathlib import Path
import select
import signal
import socket
import stat
import struct
import sys
import threading
from time import monotonic

from .cross_attended import endpoint_refusal
from .cross_dial import DirectBind, DirectTarget, SshRelay, SshTarget, missing_grant, selected_target
from .cross_lan_tls import LanPairChannel, SshPairChannel, local_host, remaining
from .cross_pair import JoinTimeout, Pairing, PairUnreached, SHOW_ADDRESS_REMEDY
from .copy import register
from .cross_pair_codes import canonical, sorted_grant
from .cross_pair_surface import TerminalSurface
from .errors import ProtocolRefusal
from .inbound_hold import _seat_context, _terminal
from .uninstall import refusal_sentences
from .root import FloatiRoot
from .registry import Registry


_WAKE_STAMP = "pair show and join, --wake; OPUS-RULED 2026-12-23"
_NO_WAKE_REMEDY = register("cross.pair.wake.remedy", "Leave out --wake.", _WAKE_STAMP)
_NO_WAKE = register("cross.pair.wake.detail", "Floati cannot wake an agent for a message from another machine yet. "
                    + _NO_WAKE_REMEDY, _WAKE_STAMP)
_OPENSSL_STAMP = "pairing without a usable openssl; OPUS-RULED 2026-12-23"
_NO_OPENSSL_NEEDED = register(
    "cross.pair.openssl.remedy",
    "Floati needs openssl at /usr/bin/openssl or /bin/openssl, and found none that it can trust.", _OPENSSL_STAMP)
_NO_OPENSSL = register("cross.pair.openssl.detail", "Nothing was paired here. " + _NO_OPENSSL_NEEDED, _OPENSSL_STAMP)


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


def _unreached(code, address):
    """The causes and phrases a send gives when it cannot connect. `code` None is something that is not Floati."""
    from .cross_address import COPY

    phrase = COPY["cross.peer.dial." + (code or "other")]
    return PairUnreached(code or "cross_transport_unreachable", address, phrase)


class DialedPairChannel(OwnedPairChannel):
    """The joining side of a direct connection. Until a first message arrives, no pairing was reached at `address`."""

    address = None  # Set by the dialler. Cleared by the first message.

    def receive(self, deadline):
        if self.address is None:
            return super().receive(deadline)
        try:
            payload = super().receive(deadline)
        except TimeoutError:
            raise _unreached("cross_transport_unreachable", self.address) from None
        except (EOFError, ConnectionError):  # A closed pairing window: the listener takes its port back.
            raise _unreached("cross_peer_silent_close", self.address) from None
        except ProtocolRefusal:  # Not even the length of a pairing message.
            raise _unreached(None, self.address) from None
        self.address = None
        return payload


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
                    carrier = DialedPairChannel if isinstance(selected, DirectTarget) else OwnedPairChannel
                    channel = carrier(stream, self.role, leaf.certificate, leaf.key, runtime, password=leaf.password)
                    if isinstance(selected, DirectTarget):
                        channel.address = selection["address"]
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
        if isinstance(selected, DirectBind):
            # Only this exact, still unanswered direct connection can give
            # its place back. The next connect rechecks the opening and loan.
            def discard_unanswered():
                if self.backend.stream is not channel or self.backend.opening is not opening:
                    raise missing_grant()
                self.backend.stream = None
                self.used = False
            channel.discard_unanswered = discard_unanswered
        self.backend.stream = channel
        return channel

    def _accept_direct(self, opening, selected, deadline):
        """One connection on the running listener's own port, borrowed for this wait and then given back."""
        with self.services.pair_listener(opening, selected, deadline) as (listener, loan, bound):
            with self.services.own_pair_carrier(opening, listener):
                self.surface.show_wait(bound, deadline)
                while True:
                    try:
                        ready = select.select([listener, loan], [], [], remaining(deadline))[0]
                    except TimeoutError:
                        raise JoinTimeout from None
                    if loan in ready:
                        raise endpoint_refusal()  # The listener took its port back.
                    if listener in ready:
                        try:
                            stream, _ = listener.accept()
                        except BlockingIOError:
                            continue
                        # An `any` listener also hears other networks. The person chose this one address.
                        if ip_address(local_host(stream)) != ip_address(selected.host.strip("[]")):
                            stream.close()
                            continue
                        stream.setblocking(True)
                        return stream

    def _dial_direct(self, opening, selected, deadline):
        family, address = _numeric_endpoint(selected)
        stream = socket.socket(family, socket.SOCK_STREAM)
        try:
            with self.services.own_pair_carrier(opening, stream):
                stream.settimeout(remaining(deadline))
                try:
                    stream.connect(address)
                except OSError:  # Refused, unroutable, or nothing answered in time.
                    raise _unreached("cross_transport_unreachable", json.loads(self.selection)["address"]) from None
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
                        try:
                            stream, _ = listener.accept()
                        except (TimeoutError, socket.timeout):  # Two classes until Python 3.10.
                            raise JoinTimeout from None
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


@contextmanager
def hangup_stops():
    """A closed terminal, or a polite kill, ends an attended pairing the way Ctrl-C does: it cleans up first."""
    def stop(number, frame):
        for each in previous:
            signal.signal(each, signal.SIG_IGN)
        raise KeyboardInterrupt

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGHUP, signal.SIGTERM):
            previous[number] = signal.signal(number, stop)
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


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
        with hangup_stops():
            return Pairing(backend).run(role, surface, connection.connect, label=label, address="",
                                        label_hint=label_hint, allowlist=allowlist, wake_list=wake_list,
                                        ssh_launcher=services.ssh_launcher, transport=selection, expires=expires)
    finally:
        os.close(descriptor)


def register_attended(verbs):
    for verb, role in (("show", "S"), ("join", "T")):
        command = verbs.add_parser(verb, floati_mcp_exposure="never")
        command.add_argument("--root", required=True, metavar="ROOT")
        command.add_argument("--label", default="peer")
        command.add_argument("--allow", action="append", default=[])
        # Not offered: nothing reads the stored list. Still read, so that it gets its own refusal.
        command.add_argument("--wake", action="append", default=[], help=argparse.SUPPRESS)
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
        command.set_defaults(handler=_run_installed, pair_role=role, person_view=_pair_sentences)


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


# What `floati cross pair` learns from the attempt it runs: whether the person has seen the result.
_attended = ContextVar("pair_attended", default=None)


def result_shown():
    seen = _attended.get()
    if seen is not None:
        seen["shown"] = True


def _pair_sentences(args, status, evidence):
    """None once the pairing screen has shown the result. A refusal before that is said in words."""
    if getattr(args, "pair_shown", False):
        return None
    return refusal_sentences(args, status, evidence)


def _run_installed(args):
    from .cross_optin import require_tls
    from .cross_pair_material import trusted_openssl

    if args.wake:
        raise ProtocolRefusal("cross_wake_unavailable", _NO_WAKE, _NO_WAKE_REMEDY)
    root = FloatiRoot.open_direct_home(args.root)
    require_tls()  # Later it would only read as a terminal that does not qualify.
    if trusted_openssl() is None:  # Later it would only read as "Nothing was paired here".
        raise ProtocolRefusal("cross_openssl_unavailable", _NO_OPENSSL, _NO_OPENSSL_NEEDED)
    selection = _person_selection(args)
    try:
        target = selected_target(selection, args.pair_role)
    except ProtocolRefusal as exc:
        if args.pair_role == "S" and selection["name"] == "direct" and exc.code == "cross_endpoint_unproved":
            raise ProtocolRefusal("cross_endpoint_unproved", exc.detail, SHOW_ADDRESS_REMEDY) from None
        raise
    services = open_pair_services(root)
    if isinstance(target, SshTarget):
        from .cross_ssh import _SSH_EXECUTABLE, UNQUALIFIED
        from .cross_ssh_producer import dial_remedy
        from .cross_ssh_qualification import qualified

        if not qualified(services.metadata, _SSH_EXECUTABLE, target, True):
            raise ProtocolRefusal("cross_runtime_unsupported", UNQUALIFIED, dial_remedy(root))
    services.require_enabled()
    if isinstance(target, DirectBind):
        services.require_listening(target)
    seen = {"shown": False}
    token = _attended.set(seen)
    try:
        result = run_attended(root, services, role=args.pair_role, selection=selection,
                              label=args.label, label_hint=args.label, allowlist=args.allow, wake_list=args.wake)
    finally:
        _attended.reset(token)
        args.pair_shown = seen["shown"]
    return _pair_result(result)


def _pair_result(result):
    evidence = {"state": result.state, "pair_id": result.pair_id}
    if result.diagnostic is not None:
        evidence["diagnostic"] = result.diagnostic.record()
    if result.peer_reported_commit:
        evidence["peer_reported_commit"] = True
    if result.cause:
        evidence["cause"] = result.cause
        if result.phase:
            evidence["code"] = "cross_pairing_timeout"
    if result.phase:
        evidence["phase"] = result.phase
    if result.advisory:
        evidence["advisory"] = result.advisory
    if result.verified_final:
        evidence.update(verified_final=result.verified_final, verified_pair_id=result.verified_pair_id)
    if result.state in {"unknown", "pending"}:
        return "degraded", evidence, 35
    if result.cause == "cross_pairing_timeout":
        return "no_result", evidence, 32
    if result.state == "absent" and result.cause == "cross_transport_ssh_failed":
        evidence["code"] = result.cause
        return "degraded", evidence, 35
    if result.state == "absent" and result.cause in {
            "cross_pairing_code_mismatch", "cross_pairing_self", "cross_pairing_protocol",
            "cross_pairing_possession", "cross_pairing_collision", "cross_pair_capacity",
            "cross_pair_label_in_use"}:
        evidence["code"] = result.cause
        if result.remedy:
            evidence["remedy"] = result.remedy
        if result.destination:
            evidence["destination"] = result.destination
        return "refused", evidence, 20
    if result.ended_alone:  # A pairing that ended by itself never exits 0.
        if result.cause:
            evidence["code"] = result.cause
        return "degraded", evidence, 35
    return "ok", evidence, 0
