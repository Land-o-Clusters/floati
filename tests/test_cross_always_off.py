"""Seeded sample of the always-off interruption sweep.

The exhaustive driver lives outside the suite. This module draws a seeded
sample and prints the seed and the time it took. No interruption
may leave a person without a way out, so there are no marks for known ones.
"""
from __future__ import annotations

import os
import random
import time
import unittest
from tempfile import TemporaryDirectory

from tests.cross_always_off import expand, run_case, trace_life
from tests.temp_roots import REAL_TEMP_ROOT


SEED = 792298
SAMPLE = 2


class AlwaysOffSampleTests(unittest.TestCase):
    def test_seeded_sample_of_interrupted_life_can_retry_or_disable(self):
        print("seed", SEED, flush=True)
        rng = random.Random(SEED)
        started = time.monotonic()
        with TemporaryDirectory(dir=REAL_TEMP_ROOT) as directory:
            trace = os.path.join(directory, "trace")
            os.mkdir(trace, 0o700)
            points, errors, _ = trace_life(trace)
        self.assertEqual([], errors)
        cases = expand(points)
        chosen = [cases[rng.randrange(len(cases))] for _ in range(SAMPLE)]
        for case in chosen:
            with TemporaryDirectory(dir=REAL_TEMP_ROOT) as directory:
                row = run_case(directory, case)
            key = (row["n"], row["when"], row["cause"], row["short"])
            cause = (row["site"], row["operation"], row["kind"], row["command"])
            if row["result"] == "skipped":
                self.fail(f"skipped {key} {cause} {row['way']}")
            if row["result"] == "stuck":
                self.fail(f"stuck {key} {cause} way={row['way']} leftover={row['leftover']}")
        print("sample", SAMPLE, "seconds", round(time.monotonic() - started, 3), flush=True)
