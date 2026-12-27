"""The attended listen plan, its panel lines, and the installed `cross listen` process (NET-LAN-1b-i).

Nothing listens before a person approves `cross enable --listen`. The listener opens the
key store before anything else, and a start outside its unit refuses. Sockets open only through `LanTransport.listen`; this module imports no socket.
"""
from __future__ import annotations

from hashlib import sha256
from ipaddress import ip_address
import re
import shlex

from .copy import register
from .cross_attended import endpoint_bind_spec
from .errors import ProtocolRefusal


_DRAFT = "DRAFT-OPUS 2026-12-14"
_PANEL = "cross enable panel, NET-LAN-1b; " + _DRAFT
COPY = {key: register(key, value, surface) for key, value, surface in (
    ("cross.enable.panel.no_port", "It opens no port and starts no background service.",
     _PANEL + " (no listen, unit none)"),
    ("cross.enable.panel.bind", "It listens on {address}, reachable from {reach}.", _PANEL + " (one line per bind)"),
    ("cross.enable.panel.reach.loopback", "this machine only", _PANEL + " (reach)"),
    ("cross.enable.panel.reach.address", "the network that address is on", _PANEL + " (reach)"),
    ("cross.enable.panel.reach.wildcard", "every network this machine joins", _PANEL + " (reach)"),
    ("cross.enable.panel.wildcard",
     "Listening on any address includes IPv6, and every network this machine joins later, "
     "not only the one it is on now.", _PANEL + " (only with any)"),
    ("cross.enable.panel.service",
     "It installs a background service, {label}, that starts when you log in and keeps listening "
     "until you turn cross-machine off.", _PANEL + " (unit requested)"),
    ("cross.listen.address_invalid.detail", "{value} is not an address and port Floati can listen on.",
     "cross_lan_address_invalid detail; " + _DRAFT),
    ("cross.listen.address_invalid.remedy",
     "Give an IP address on this machine and a port, for example 192.168.1.20:47210, or any:47210.",
     "cross_lan_address_invalid remedy; " + _DRAFT),
    ("cross.listen.bind_unapproved.detail", "{address} is not an address approved for this folder.",
     "cross_lan_bind_unapproved detail; " + _DRAFT),
    ("cross.listen.bind_unapproved.remedy",
     "To listen there, run floati cross disable --root {root}, then "
     "floati cross enable --root {root} --listen {address}.", "cross_lan_bind_unapproved remedy; " + _DRAFT),
    ("cross.listen.hand_start.detail",
     "floati cross listen runs only as the background service that cross enable --listen installs.",
     "cross listen started outside its unit, detail; " + _DRAFT),
    ("cross.listen.hand_start.remedy",
     "Nothing to run here: the service starts by itself when you log in. "
     "floati cross status --root {root} shows whether it is listening.",
     "cross listen started outside its unit, remedy; " + _DRAFT),
)}
_WILDCARD = "any"
_ADDRESS = re.compile(r"(\[[^\[\]]+\]|[^:\[\]]+):([0-9]{1,5})", re.ASCII)


def address_refusal(value):
    return ProtocolRefusal("cross_lan_address_invalid",
                           COPY["cross.listen.address_invalid.detail"].format(value=value),
                           COPY["cross.listen.address_invalid.remedy"])


def bind_spec(value):
    """Spell one person-named listen address: an IP literal on this machine, or any, and a port."""
    match = _ADDRESS.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise address_refusal(value)
    host, port = match[1], int(match[2])
    bare = host[1:-1] if host.startswith("[") else host
    if host != _WILDCARD:
        try:
            if ip_address(bare).is_unspecified:
                raise ValueError
        except ValueError:
            raise address_refusal(value) from None
    if not 1 <= port <= 65535:
        raise address_refusal(value)
    try:
        return endpoint_bind_spec({"host": bare, "port": port})
    except ProtocolRefusal:
        raise address_refusal(value) from None


# Design §3.4: 64 bytes within 5 s of accept, then 10 s of handshake. `LanTransport` holds each part to its own.
HANDSHAKE_SECONDS = 15.0


def bind_host_port(spec):
    match = _ADDRESS.fullmatch(spec)
    host = match[1]
    return (host[1:-1] if host.startswith("[") else host), int(match[2])


def unit_label(root, unit):
    """The listener unit's label for this root: stable before any enable token exists."""
    digest = sha256(str(root).encode("utf-8")).hexdigest()[:32]
    return f"floati-cross-{digest}.service" if unit == "systemd-user" else f"com.landoclusters.floati.cross.{digest}"


def _reach(spec):
    host, _ = bind_host_port(spec)
    if host == _WILDCARD:
        return COPY["cross.enable.panel.reach.wildcard"]
    if ip_address(host).is_loopback:
        return COPY["cross.enable.panel.reach.loopback"]
    return COPY["cross.enable.panel.reach.address"]


def panel_lines(plan):
    """The ruled panel lines this plan selects, in order."""
    if not plan["listen"] and plan["unit"] == "none":
        return [COPY["cross.enable.panel.no_port"]]
    lines = [COPY["cross.enable.panel.bind"].format(address=spec, reach=_reach(spec)) for spec in plan["listen"]]
    if any(bind_host_port(spec)[0] == _WILDCARD for spec in plan["listen"]):
        lines.append(COPY["cross.enable.panel.wildcard"])
    if plan["unit"] != "none":
        lines.append(COPY["cross.enable.panel.service"].format(label=unit_label(plan["root"], plan["unit"])))
    return lines


def command_root(root):
    return shlex.quote(str(root))


def hand_start_refusal(root):
    remedy = COPY["cross.listen.hand_start.remedy"]
    if root is None:
        remedy = remedy[:remedy.index("when you log in.") + len("when you log in.")]
    else:
        remedy = remedy.format(root=command_root(root))
    return ProtocolRefusal("cross_listener_unavailable", COPY["cross.listen.hand_start.detail"], remedy)


def _bind_unapproved(spec, root):
    return ProtocolRefusal("cross_lan_bind_unapproved",
                           COPY["cross.listen.bind_unapproved.detail"].format(address=spec),
                           COPY["cross.listen.bind_unapproved.remedy"].format(root=command_root(root), address=spec))


def serve(peer, specs, stop, root, *, accept_seconds=1.0, sessions=8):
    """Listen on each approved bind and serve each authenticated session until `stop` is set.

    The sockets open in `LanTransport.listen`, through the peer's journal authority,
    which reads back `listening` here and `inert` after close. `accept_seconds` is only how often a loop
    looks at `stop`: each connection it takes has its own handshake deadline and its own thread, so neither
    the tick nor a silent stranger can cut another one short.
    """
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from time import monotonic

    from .cross_channel import LocalChannel, PortLoans
    from .cross_lan import LanAddress
    from .cross_session import STREAM_WAIT, StreamOwners, own_stream

    peer.journal.stopping = stop.is_set
    listeners = []
    owners = StreamOwners(STREAM_WAIT)
    loans = PortLoans(peer.journal, stop)
    channel = LocalChannel(peer.journal.directory, owners, loans=loans)
    arriving = set()
    try:
        for spec in specs:
            host, port = bind_host_port(spec)
            try:
                listener = peer.transport.listen(LanAddress(host, port))
            except ProtocolRefusal as refusal:
                if refusal.code == "cross_lan_bind_unapproved":
                    raise _bind_unapproved(spec, root) from None
                raise
            listeners.append(listener)
            loans.offer(spec, listener)
        # R8.4: publish no endpoint until the shared request channel is ready.
        channel.open()
        for listener in listeners:
            peer.authority.mark_listening(listener.endpoint)
        with ThreadPoolExecutor(max_workers=sessions) as pool:
            def end_arrivals():
                for raw in list(arriving):
                    try:
                        raw.shutdown(2)  # Wakes its thread at once. SHUT_RDWR, without importing socket here.
                    except OSError:
                        pass

            def arrive(listener, raw, accepted_at):
                try:
                    session = listener.authenticate(raw, accepted_at, accepted_at + HANDSHAKE_SECONDS)
                finally:
                    arriving.discard(raw)
                if session is None:
                    return
                try:
                    pool.submit(own_stream, session, owners, stop)
                except RuntimeError:
                    session.close()  # The listener stopped while this one authenticated.

            def accept_loop(listener):
                while not stop.is_set():
                    raw = loans.take(listener, accept_seconds)
                    if raw is not None:
                        arriving.add(raw)
                        try:
                            threading.Thread(target=arrive, args=(listener, raw, monotonic()), daemon=True).start()
                        except RuntimeError:  # No more threads: lose this connection, never the loop.
                            arriving.discard(raw)
                            raw.close()

            threads = [threading.Thread(target=accept_loop, args=(listener,), daemon=True) for listener in listeners]
            for thread in threads:
                thread.start()
            stop.wait()
            channel.close()
            owners.wake_all()
            end_arrivals()
            for thread in threads:
                thread.join()
            end_arrivals()  # One taken just before the stop.
    finally:
        channel.close()
        for listener in listeners:
            listener.close()
            peer.authority.retire(listener.endpoint)
    return [listener.endpoint for listener in listeners]


def run_listen(*, unit_pid=None, stop=None, handle_sigterm=False):
    """`cross listen`: the installed listener, reached only from its unit and past the store gate.

    The unit check compares this process's pid with the one the platform's unit manager
    reports for the root's label. No environment variable is consulted.
    """
    import os
    import signal
    import threading

    from .cross_authority import Capability
    from .cross_installed import configured_root
    from .cross_optin import _installed_destination, _installed_peer, _plan, open_backend
    from .cross_unit import unit_pid as platform_unit_pid
    from .framing import decode_frames

    unit_pid = platform_unit_pid if unit_pid is None else unit_pid
    root, payload = configured_root(_installed_destination())
    row, = decode_frames(payload)
    if row["schema_version"] != 2:
        raise hand_start_refusal(root.tenant_home)
    store, effects = open_backend(root, _plan(root)["store"])
    if unit_pid(unit_label(row["root"], row["unit"]), row["unit"]) != os.getpid():
        raise hand_start_refusal(root.tenant_home)
    peer = _installed_peer(root, store, effects, payload)
    peer.journal.maintain(Capability("M", verb="maintain"))
    stop = threading.Event() if stop is None else stop
    previous = None
    if handle_sigterm and threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, lambda *_: stop.set())
    try:
        endpoints = serve(peer, row["listen"], stop, root.tenant_home)
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    return {"state": "stopped", "endpoints": endpoints}
