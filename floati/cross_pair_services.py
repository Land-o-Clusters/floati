"""The installed services for one attended show or join (NET-CROSS-1b).

`cross_pair_adapter.open_pair_services(root)` builds this only after `open_backend` admitted
the store, so an unqualified store never reaches it. It binds this root's journal and the
installed pair material (NET-CROSS-1a) as the ceremony's backend and resources, and holds
the window, carrier and relay custody the adapter asks for.
"""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import PurePosixPath
import re
import shlex

from .cross_attended import endpoint_refusal
from .cross_lan_tls import TlsRuntime
from .cross_pair_adapter import peer_user
from .cross_pair_installed import publish_window, window_directory
from .cross_pair_material import InstalledPairMaterial
from .cross_pair_storage import AttendedBackend
from .cross_ssh_qualification import installed_ssh_runtime
from .errors import ProtocolRefusal


_COMPONENT = re.compile(r"[A-Za-z0-9._-]{1,64}\Z")


def this_launcher(metadata):
    """This installation's launcher (design §3.5.1's LAUNCHER grammar), else "".

    The launcher starts Python through runpy, so argv[0] names a module file and never the launcher.
    """
    launcher = str(metadata.parent / "scripts" / "floati")
    parts = launcher.split("/")
    if (not launcher.startswith("/") or launcher.endswith("/") or len(launcher.encode("utf-8")) > 255
            or any(not _COMPONENT.fullmatch(part) or part in (".", "..") for part in parts[1:])):
        return ""
    return str(PurePosixPath(launcher))


class InstalledPairServices:
    def __init__(self, root, store, effects):
        from .cross_journal import TRAFFIC_LOCK_WAIT
        from .cross_optin import _journal

        self.root = root
        self.metadata = effects.metadata
        self.material = InstalledPairMaterial(root, store)
        self.journal, _ = _journal(root, store, effects, approve=lambda phase, body: False,
                                   prove_pair_material=self.material.prove)
        # Pairing waits for this folder's lock as long as traffic does. No wait for a person holds it.
        self.journal.lock_wait = TRAFFIC_LOCK_WAIT
        self.material.journal = self.journal
        self.tls_runtime = TlsRuntime.current()
        self.ssh_launcher = this_launcher(self.metadata)
        self._backend = None
        self._carriers = set()

    def pair_backend(self, root):
        if root.tenant_home != self.root.tenant_home:
            raise endpoint_refusal()
        self._backend = AttendedBackend(self.journal, self.material)
        return self._backend

    def _runtime_qualified(self):
        try:
            self.tls_runtime.require()
        except ProtocolRefusal:
            return False
        return True

    def qualify_terminal(self, descriptor, role, selection):
        """The person's own foreground terminal, on a runtime that can authenticate the pair."""
        try:
            foreground = os.isatty(descriptor) and os.tcgetpgrp(descriptor) == os.getpgrp()
        except OSError:
            return False
        return foreground and role in ("S", "T") and isinstance(selection, dict) and self._runtime_qualified()

    def require_opening(self, opening):
        if self._backend is None:
            raise endpoint_refusal()
        self._backend.require_live(opening)

    @contextmanager
    def own_pair_carrier(self, opening, stream):
        self.require_opening(opening)
        self._carriers.add(stream)
        try:
            yield
        finally:
            self._carriers.discard(stream)

    def require_enabled(self):
        """Say what an unfinished or absent start needs, before a pairing touches this folder."""
        from .cross_address import COPY as ADDRESS_COPY
        from .cross_pair_installed import unfinished_start

        unfinished = unfinished_start(self.root, self.journal)
        if unfinished is not None:
            detail, remedy = unfinished
            raise ProtocolRefusal("cross_enable_approval_invalid", detail, remedy)
        if not self.journal.directory.is_dir():
            raise ProtocolRefusal("cross_disabled", ADDRESS_COPY["cross.peer.g2.disabled"],
                                  ADDRESS_COPY["cross.peer.g2.disabled.remedy"].format(
                                      root=shlex.quote(str(self.root.path))))

    def require_listening(self, selected):
        """Refuse a direct show, before anything starts, that could only save a pair nobody can reach."""
        from .cross_channel import COPY, listener_running
        from .cross_listen import _bind_unapproved, bind_spec, command_root
        from .cross_optin import _latest_start

        spec = bind_spec(f"{selected.host}:{selected.port}")
        start = _latest_start(self.journal.read_committed(require_settled=True).records)
        approved = [] if start is None else start["plan"]["listen"]
        if spec not in approved and "any:%d" % selected.port not in approved:
            raise _bind_unapproved(spec, self.root.tenant_home)
        if not listener_running(self.journal.directory):
            raise ProtocolRefusal("cross_listener_unavailable",
                                  COPY["cross.pair.listener_stopped.detail"].format(address=spec),
                                  COPY["cross.pair.listener_stopped.remedy"].format(
                                      root=command_root(self.root.tenant_home)))

    @contextmanager
    def pair_listener(self, opening, selected, deadline):
        """The running listener's own open socket, the connection that keeps the loan, and the shown address."""
        from .cross_channel import borrow_listener
        from .cross_listen import bind_host_port, bind_spec

        self.require_opening(opening)
        spec = bind_spec(f"{selected.host}:{selected.port}")
        with borrow_listener(self.journal.directory, spec, opening.opening_id, self.material.ceremony_lock,
                             deadline) as (listener, loan):
            yield listener, loan, bind_host_port(spec)

    def window_path(self, opening):
        self.require_opening(opening)
        return window_directory(self.root) / opening.token[:16]

    @contextmanager
    def publish_window(self, opening, window, listener):
        self.require_opening(opening)
        with publish_window(self.root, opening, window):
            yield

    def require_relay(self, opening, stream):
        """The relay that connected is this user's: the one sshd started for the joining person."""
        self.require_opening(opening)
        try:
            user = peer_user(stream)
        except OSError:
            user = None
        if user != os.geteuid():
            raise endpoint_refusal()

    def open_ssh(self, target, *, bootstrap):
        """The installed SSH client, admitted only by this install's device qualification (1d)."""
        return installed_ssh_runtime(self.metadata).open(target, bootstrap=bootstrap)
