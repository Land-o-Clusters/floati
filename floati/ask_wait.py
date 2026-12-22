"""Process-shared discovery for positive ask waits, scoped to one tenant.

Only a live shared flock counts. The empty lock file under existing state/
contains no receipt or payload. An exclusive epoch barrier serializes probes
and removal against short shared-barrier joins, never against the wait itself.
"""

from __future__ import annotations

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from .bus_epoch import (
    EpochAcquisitionAbandoned, _require_owned_epoch_guard, abandon_contended_acquisition,
    epoch_guard, without_epoch_turnstile_creation,
)
from .errors import DurabilityFailure, FloatiError, ProtocolRefusal
from .jsonl import _locked_path


def _unavailable():
    return DurabilityFailure(
        "ask_wait_unavailable",
        "DRAFT - Check the tenant's private ask wait lock before retrying the command.",
    )


def _open(root, question_id, stack, *, create):
    home = _require_owned_epoch_guard(root, exclusive=not create).descriptor
    digest = hashlib.sha256(question_id.encode("ascii")).hexdigest()
    relative = Path("state") / f"ask-wait-{digest}.lock"
    try:
        if create:
            with suppress(FileExistsError):
                os.mkdir("state", 0o700, dir_fd=home)
        parent = os.open("state", os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=home)
        stack.callback(os.close, parent)
        directory = os.fstat(parent)
        if directory.st_uid != os.geteuid() or directory.st_mode & 0o022:
            raise _unavailable()
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(relative.name, flags | (os.O_CREAT if create else 0), 0o600, dir_fd=parent)
        stack.callback(os.close, fd)
    except FileNotFoundError:
        if not create:
            return None
        raise _unavailable()
    except OSError as exc:
        raise _unavailable() from exc

    def verify():
        home = _require_owned_epoch_guard(root).descriptor
        try:
            info = os.fstat(fd)
            named = os.stat(relative.name, dir_fd=parent, follow_symlinks=False)
            current = os.stat("state", dir_fd=home, follow_symlinks=False)
        except OSError as exc:
            raise _unavailable() from exc
        if (not os.path.samestat(current, directory) or current.st_uid != os.geteuid()
                or current.st_mode & 0o022 or not os.path.samestat(info, named)
                or not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size):
            raise _unavailable()

    @contextmanager
    def lock(*, exclusive):
        with _locked_path(
            root.tenant_home / relative, relative=relative, exclusive=exclusive,
            timeout_seconds=0, order_tracked=False,
            # The outer stack owns fd through the final exclusive probe.
            # _locked_path unlocks explicitly before closing this view.
            _open_handle=lambda: os.fdopen(fd, "rb", closefd=False),
        ):
            verify()
            yield

    verify()
    return parent, relative.name, lock


@contextmanager
def active_wait(root, question_id):
    """Join before the first observation. Drop the lock on every exit path."""
    with ExitStack() as files, ExitStack() as held:
        with epoch_guard(root):
            parent, name, lock = _open(root, question_id, files, create=True)
            try:
                held.enter_context(lock(exclusive=False))
            except ProtocolRefusal as exc:
                # Publication may already have succeeded. A conflicting
                # exclusive holder is not a pre-publication refusal.
                raise _unavailable() from exc
        files.callback(_discard_unused, root, parent, name, lock)
        yield


def _discard_unused(root, parent, name, lock):
    # Best effort only. A crash or contention can leave an inert file.
    # Never unlink a peer's lock or race a new join.
    with suppress(EpochAcquisitionAbandoned, OSError, FloatiError), ExitStack() as cleanup:
        with abandon_contended_acquisition(lambda: True), without_epoch_turnstile_creation():
            cleanup.enter_context(epoch_guard(root, exclusive=True))
        with lock(exclusive=True):
            os.unlink(name, dir_fd=parent)


def has_active_wait(root, question_id):
    """Probe only under the reader's exclusive, non-creating snapshot guard."""
    with ExitStack() as files:
        opened = _open(root, question_id, files, create=False)
        if opened is None:
            return False
        _, _, lock = opened
        try:
            with lock(exclusive=True):
                return False
        except ProtocolRefusal as exc:
            if exc.code != "ledger_lock_timeout" or not isinstance(exc.__cause__, BlockingIOError):
                raise
        # Distinguish a shared waiter from an unexpected exclusive holder.
        with lock(exclusive=False):
            return True
