"""Sample exact durable-record validation outcomes within the unit-test budget."""

import os
from pathlib import Path
import subprocess
import sys
import unittest

from scripts.validate_record_differential import encode, mutations, outcome, read_rows, signature

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "tests/fixtures/validate-record-sampled-golden.jsonl.gz"


class ValidateRecordGoldenTests(unittest.TestCase):
    def test_record_outcomes_match_the_sampled_golden(self):
        # Legacy refusals can name the first invalid member of a set.
        if os.environ.get("PYTHONHASHSEED") != "1":
            child = subprocess.run(
                [sys.executable, "-B", "-m", "unittest", self.id()],
                cwd=ROOT,
                env={**os.environ, "PYTHONHASHSEED": "1"},
                capture_output=True,
                text=True,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
            return

        rows = read_rows(GOLDEN)
        header = next(rows)
        kinds_seen = set()
        refusals = set()
        for record, tenant, kinds, source, cases in rows:
            kind = record["kind"]
            kinds_seen.add(kind)
            variants = dict(mutations(record))
            allowed = frozenset(kinds)
            for mutation, integrity, expected in cases:
                actual = outcome(variants[mutation], tenant, allowed, integrity)
                if encode(actual) != encode(expected):
                    self.fail(f"{kind} | {mutation} | integrity={integrity} ({source}): "
                              f"expected {encode(expected)}, got {encode(actual)}")
                if actual[0] == "refused":
                    refusals.add(signature(kind, (mutation, integrity, actual)))
        self.assertEqual(sorted(kinds_seen), header["kinds"])
        self.assertEqual(len(refusals), header["kind_refusals"])
        self.assertEqual(len({key[1:] for key in refusals}), header["exact_refusals"])
