"""A second real process that holds one root's cross-machine journal lock."""
from __future__ import annotations

import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

_HOLD = """
import fcntl, sys, time
handle = open(sys.argv[1], 'a+b')
fcntl.flock(handle, fcntl.LOCK_EX)
print('held', flush=True)
if len(sys.argv) > 2:
    time.sleep(float(sys.argv[2]))
    fcntl.flock(handle, fcntl.LOCK_SH)
time.sleep(120)
"""


@contextmanager
def held(cross: Path, *, shared_after: float | None = None):
    """Hold `cross`'s journal lock for the block.

    With `shared_after`, the hold becomes a shared one after that many seconds: reads then pass and a write still waits.
    """
    cross.mkdir(mode=0o700, exist_ok=True)
    argv = [sys.executable, "-c", _HOLD, str(cross / "journal.lock")]
    if shared_after is not None:
        argv.append(str(shared_after))
    with subprocess.Popen(argv, stdout=subprocess.PIPE, text=True) as other:
        try:
            if other.stdout.readline() != "held\n":
                raise AssertionError("the other process did not take the journal lock")
            yield
        finally:
            other.kill()
