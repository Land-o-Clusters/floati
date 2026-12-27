"""Count one real rolled poll and replay existing controls in fresh interpreters.

Run explicitly with python -B -m tests.probe_waiter_memo_key [--all].
Keep the original class and its test population intact. Default to the
three order-sensitive ids. --all checks each id in isolation, serially.
"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests import probe_waiter_projection_memo as probe
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_waiter_projection_memo import WaiterProjectionMemoTests


ORDER_SENSITIVE = (
    "test_unchanged_rolled_history_reuses_native_admission",
    "test_supported_suffixes_extend_without_full_replay",
    "test_rolled_foreign_suffixes_reuse_proven_current_and_historical_state",
)


def counted(fixture, *, native):
    calls = 0

    def count(_frame, event, _arg):
        nonlocal calls
        if event == "call":
            calls += 1

    previous = sys.getprofile()
    try:
        sys.setprofile(count)
        selection = fixture.select(native=native)
    finally:
        sys.setprofile(previous)
    return calls, probe.wire(selection)


def rolled_poll(base, harness):
    from floati.cursor_presentations import CursorPresentationLedger

    fixture = probe.NativeFixture(base / harness, harness)
    fixture.seed_rolled()
    fixture.plane = CursorPresentationLedger(fixture.root)
    cold = probe.wire(fixture.select())
    admission = fixture.plane._load_memo
    warm, candidate = counted(fixture, native=False)
    hit = admission is not None and fixture.plane._load_memo is admission
    native, oracle = counted(fixture, native=True)
    print(harness, "warm", warm, "native", native, "first hit", hit,
          "same bytes", cold == candidate == oracle, flush=True)
    return warm <= native and hit and cold == candidate == oracle


def isolated(name):
    test_id = WaiterProjectionMemoTests(name).id()
    with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as home:
        child = subprocess.run([sys.executable, "-B", "-m", "unittest", test_id],
            env=dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(test_id, "rc", child.returncode, flush=True)
    if child.returncode:
        # Failure details can include several complete serialized histories.
        for line in child.stdout.splitlines():
            if line.startswith(("FAIL", "ERROR", "Ran ", "ImportError", "ModuleNotFoundError")):
                print(line[:500], flush=True)
    return child.returncode == 0 and "Ran 1 test " in child.stdout and "skipped=" not in child.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as temporary:
        with probe.private_runtime(Path(temporary) / "ambient"):
            results = [rolled_poll(Path(temporary), harness) for harness in probe.HARNESS_NAMES]
    names = (unittest.defaultTestLoader.getTestCaseNames(WaiterProjectionMemoTests)
             if args.all else ORDER_SENSITIVE)
    results.extend(isolated(name) for name in names)
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
