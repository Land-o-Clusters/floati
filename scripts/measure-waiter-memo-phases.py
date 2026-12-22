#!/usr/bin/env python3
"""Per-phase wall timer for the waiter projection memo test class.

Runs tests.test_waiter_projection_memo.WaiterProjectionMemoTests in this
process and splits its wall time into the fixture phases of
tests/probe_waiter_projection_memo.py: seed construction (NativeFixture
construction and seed_rolled), seed snapshot and verification, restore, and
the controls themselves (native oracle and memo selection, sends,
publication, adapters, rolls and the remainder). Every wrapper delegates
with the same arguments and returns or raises exactly what the wrapped call
does; names a tree lacks are skipped and listed, so one copy of this file
times the base and the tip alike.

Every NativeFixture construction is recorded with its harness and shape
(plain, rolled, or an explicit root home). A construction whose harness and
shape repeat an earlier one in the same run is counted as duplicate seed
construction.

Run from the worktree root, under a scratch HOME and TMPDIR. It is a timer,
not a gate: it prints JSON and exits 0 only when every executed test passed.
"""

import argparse
import json
import os
from pathlib import Path
import platform
import random
import sys
import threading
import time
import unittest


CLASS = "tests.test_waiter_projection_memo.WaiterProjectionMemoTests"

# (dotted attribute inside the probe module, phase). Missing names are skipped.
WRAPPED = (
    ("NativeFixture.__init__", "construct"),
    ("NativeFixture.seed_rolled", "seed_roll"),
    ("NativeFixtureBank.__init__", "bank_snapshot"),
    ("NativeFixtureBank.restore", "restore"),
    ("NativeSeedShelf.bank", "shelf_lend"),
    ("NativeSeedShelf._build", "shelf_build"),
    ("NativeSeedShelf._verify", "shelf_verify"),
    ("NativeFixture.roll", "roll"),
    ("NativeFixture.publish", "publish"),
    ("NativeFixture.send", "send"),
    ("NativeFixture.select", "select"),
    ("NativeFixture.adapter", "adapter"),
)
# select(native=True) is the independent native oracle; select() is the memo.
SPLIT = {"select": lambda kwargs: "select_native" if kwargs.get("native") else "select_waiter"}
SEED_PHASES = frozenset({"construct", "seed_roll"})


class PhaseClock:
    """Exclusive and outermost-inclusive seconds per phase, main thread only."""

    def __init__(self):
        self.local = threading.local()
        self.main = threading.main_thread()
        self.exclusive = {}
        self.inclusive = {}
        self.calls = {}
        self.other_thread_calls = 0
        self.constructions = []
        self._by_fixture = {}
        self._keep = []
        self.test = None

    def stack(self):
        if not hasattr(self.local, "frames"):
            self.local.frames = []
        return self.local.frames

    def wrap(self, owner, name, named):
        original = owner.__dict__[name]
        clock = self

        def timed(*args, **kwargs):
            if threading.current_thread() is not clock.main:
                clock.other_thread_calls += 1
                return original(*args, **kwargs)
            phase = SPLIT[named](kwargs) if named in SPLIT else named
            frames = clock.stack()
            in_seed = any(frame[0] in SEED_PHASES for frame in frames)
            in_bank = any(frame[0] in ("bank_snapshot", "shelf_build") for frame in frames)
            frame = [phase, time.perf_counter(), 0.0]
            frames.append(frame)
            try:
                return original(*args, **kwargs)
            finally:
                frames.pop()
                elapsed = time.perf_counter() - frame[1]
                clock.exclusive[phase] = clock.exclusive.get(phase, 0.0) + elapsed - frame[2]
                clock.calls[phase] = clock.calls.get(phase, 0) + 1
                if not any(other[0] == phase for other in frames):
                    clock.inclusive[phase] = clock.inclusive.get(phase, 0.0) + elapsed
                if frames:
                    frames[-1][2] += elapsed
                clock.observe(phase, args, kwargs, elapsed, in_seed, in_bank)

        setattr(owner, name, timed)
        return original

    def observe(self, phase, args, kwargs, elapsed, in_seed, in_bank):
        if phase == "construct" and len(args) >= 3:
            fixture, harness = args[0], args[2]
            record = {"test": self.test, "harness": harness,
                      "shape": "plain" if kwargs.get("root_home") is None else "root_home",
                      "construct_s": elapsed, "seed_roll_s": 0.0,
                      "in_bank": in_bank, "nested_in_seed": in_seed}
            self.constructions.append(record)
            self._by_fixture[id(fixture)] = record
            self._keep.append(fixture)
        elif phase == "seed_roll" and args:
            record = self._by_fixture.get(id(args[0]))
            if record is not None:
                record["shape"] = "rolled" if record["shape"] == "plain" else record["shape"]
                record["seed_roll_s"] += elapsed

    def totals(self):
        return {"exclusive": dict(self.exclusive), "inclusive": dict(self.inclusive),
                "calls": dict(self.calls)}


def install(clock, probe):
    installed, missing = [], []
    for dotted, phase in WRAPPED:
        owner_name, attribute = dotted.split(".")
        owner = getattr(probe, owner_name, None)
        if owner is None or attribute not in owner.__dict__:
            missing.append(dotted)
            continue
        clock.wrap(owner, attribute, phase)
        installed.append(dotted)
    return installed, missing


def difference(after, before):
    out = {}
    for kind in ("exclusive", "inclusive", "calls"):
        out[kind] = {key: value - before[kind].get(key, 0)
                     for key, value in after[kind].items()
                     if value - before[kind].get(key, 0)}
    return out


class TimedResult(unittest.TestResult):
    def __init__(self, clock, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.clock = clock
        self.per_test = {}
        self.subtest_failures = {}
        self.failed_subtests = []

    def startTest(self, test):
        super().startTest(test)
        self.clock.test = test.id().rsplit(".", 1)[-1]
        self._before = self.clock.totals()
        self._started = time.perf_counter()

    def stopTest(self, test):
        wall = time.perf_counter() - self._started
        name = test.id().rsplit(".", 1)[-1]
        self.per_test[name] = {"wall_s": wall,
                               "phases": difference(self.clock.totals(), self._before)}
        self.clock.test = None
        super().stopTest(test)

    def addSubTest(self, test, subtest, outcome):
        super().addSubTest(test, subtest, outcome)
        if outcome is not None:
            name = test.id().rsplit(".", 1)[-1]
            self.subtest_failures[name] = self.subtest_failures.get(name, 0) + 1
            self.failed_subtests.append(name + " " + subtest._subDescription())


def seed_summary(constructions, class_wall):
    seen, keys = set(), {}
    duplicate_s = first_s = 0.0
    duplicate_count = 0
    for record in constructions:
        if record["nested_in_seed"]:
            continue
        key = record["harness"] + "/" + record["shape"]
        cost = record["construct_s"] + record["seed_roll_s"]
        entry = keys.setdefault(key, {"count": 0, "seconds": 0.0, "duplicates": 0,
                                      "duplicate_seconds": 0.0, "in_bank": 0})
        entry["count"] += 1
        entry["seconds"] += cost
        entry["in_bank"] += int(record["in_bank"])
        if record["shape"] != "root_home" and key in seen:
            entry["duplicates"] += 1
            entry["duplicate_seconds"] += cost
            duplicate_s += cost
            duplicate_count += 1
        else:
            first_s += cost
        seen.add(key)
    total = duplicate_s + first_s
    return {"by_key": keys, "constructions": sum(entry["count"] for entry in keys.values()),
            "distinct_keys": len(keys), "duplicate_constructions": duplicate_count,
            "seed_seconds": total, "duplicate_seed_seconds": duplicate_s,
            "seed_share_of_class": total / class_wall if class_wall else None,
            "duplicate_seed_share_of_class": duplicate_s / class_wall if class_wall else None}


def ordered(tests, order):
    tests = sorted(tests, key=lambda test: test.id())
    if order == "reverse":
        tests.reverse()
    elif order.startswith("seed:"):
        random.Random(int(order.split(":", 1)[1])).shuffle(tests)
    elif order != "default":
        raise SystemExit("order must be default, reverse or seed:<int>")
    return tests


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="tree label recorded in the receipt")
    parser.add_argument("--order", default="default")
    parser.add_argument("--only", action="append", default=[])
    parser.add_argument("--out", required=True, help="path of the JSON receipt to write")
    args = parser.parse_args()
    root = Path.cwd()
    if not (root / "tests" / "probe_waiter_projection_memo.py").is_file():
        parser.error("run from the worktree root")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(root))
    from tests import probe_waiter_projection_memo as probe

    clock = PhaseClock()
    installed, missing = install(clock, probe)
    loaded = list(flatten(unittest.defaultTestLoader.loadTestsFromName(CLASS)))
    if args.only:
        wanted = set(args.only)
        loaded = [test for test in loaded if test.id().rsplit(".", 1)[-1] in wanted]
        if {test.id().rsplit(".", 1)[-1] for test in loaded} != wanted:
            parser.error("--only names a test the class does not define")
    tests = ordered(loaded, args.order)
    result = TimedResult(clock)
    load_before = os.getloadavg()
    started = time.perf_counter()
    unittest.TestSuite(tests).run(result)
    class_wall = time.perf_counter() - started
    load_after = os.getloadavg()

    test_wall = sum(entry["wall_s"] for entry in result.per_test.values())
    phases = clock.totals()
    seeds = seed_summary(clock.constructions, class_wall)
    receipt = {
        "label": args.label, "order": [test.id().rsplit(".", 1)[-1] for test in tests],
        "python": platform.python_version(), "platform": sys.platform,
        "load_before": load_before, "load_after": load_after,
        "class_wall_s": class_wall, "test_wall_s": test_wall,
        "class_overhead_s": class_wall - test_wall,
        "phases": phases, "seeds": seeds, "per_test": result.per_test,
        "constructions": clock.constructions,
        "installed": installed, "missing": missing,
        "other_thread_calls": clock.other_thread_calls,
        "tests_run": result.testsRun, "failures": len(result.failures),
        "errors": len(result.errors), "skipped": len(result.skipped),
        "subtest_failures": result.subtest_failures,
        "failed_subtests": result.failed_subtests,
        "failure_text": [text for _test, text in result.failures + result.errors][:5],
    }
    Path(args.out).write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n")
    print(json.dumps({"label": args.label, "tests_run": result.testsRun,
        "failures": len(result.failures), "errors": len(result.errors),
        "class_wall_s": round(class_wall, 2), "load_before": load_before,
        "failed_subtests": result.failed_subtests,
        "seed_share": seeds["seed_share_of_class"],
        "duplicate_seed_share": seeds["duplicate_seed_share_of_class"],
        "exclusive": {key: round(value, 2) for key, value in phases["exclusive"].items()},
        "missing": missing}, sort_keys=True))
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
