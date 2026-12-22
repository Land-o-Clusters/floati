"""FLOATI-MODERN-PYTHON-PARITY-1: one SHA, several interpreters, one verdict.

The comparator reads native shard receipts (`final.json`) and decides parity on
test IDs, skips with their reasons, and failures. Subtest counts are reported
per test but never decide the verdict.
"""

import importlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPOSITORY_ROOT / "scripts" / "interpreter_parity.py"
HEAD = "f" * 40
OTHER_HEAD = "e" * 40
SKIP_ID = "tests.test_a.A.test_skipped"
PLAIN_ID = "tests.test_a.A.test_plain"
SUB_ID = "tests.test_b.B.test_with_subtests"
LAST_ID = "tests.test_b.B.test_last"
EXPORT_ID = ("tests.test_export_public.ExportPublicTests."
             "test_runtime_contract_source_pins_survive_public_adaptation")


def receipt(index, ids, *, version="3.9.25", head=HEAD, count=2, subtests=2,
            reasons=None, failed=(), status="complete", digest="d" * 64):
    reasons = reasons or {}
    events = []
    for test_id in ids:
        if test_id == SKIP_ID:
            events.append({"kind": "skip", "test_id": test_id,
                           "reason": reasons.get(test_id, "Darwin only")})
            continue
        if test_id in (SUB_ID, EXPORT_ID):
            for number in range(subtests):
                events.append({"kind": "subtest_success", "test_id": test_id,
                               "subtest": "%s (case=%d, at=0x%x)" % (test_id, number, id(events))})
        events.append({"kind": "failure" if test_id in failed else "success", "test_id": test_id})
    return {
        "status": status,
        "successful": not failed,
        "source": {"head": head},
        "interpreter": {"version": version + " (main) [GCC]"},
        "shard": {"index": index, "count": count, "population_digest": digest},
        "aggregate": {"selected_ids": list(ids), "events": events},
    }


SHARD_IDS = ((SKIP_ID, PLAIN_ID), (SUB_ID, LAST_ID))


class InterpreterParityTests(unittest.TestCase):
    def setUp(self):
        self.module = importlib.import_module("scripts.interpreter_parity")
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def plant(self, label, version, overrides=None):
        """Write one interpreter's shard set; overrides map shard index -> receipt kwargs."""
        for index, ids in enumerate(SHARD_IDS, start=1):
            options = {"version": version}
            options.update((overrides or {}).get(index, {}))
            target = self.root / label / ("shard-%d" % index) / "final.json"
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps(receipt(index, ids, **options)), encoding="utf-8")
        return "%s=%s" % (label, self.root / label / "shard-*" / "final.json")

    def run_main(self, specs, shards=2, head=HEAD):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = self.module.main(["--head", head, "--shards", str(shards)] + list(specs))
        return code, json.loads(stdout.getvalue()), stderr.getvalue()

    def three(self, py39=None, py312=None, py313=None):
        return [self.plant("3.9", "3.9.25", py39),
                self.plant("3.12", "3.12.13", py312),
                self.plant("3.13", "3.13.18", py313)]

    def test_identical_sets_are_parity(self):
        code, verdict, _ = self.run_main(self.three())
        self.assertEqual((0, "parity"), (code, verdict["verdict"]))
        self.assertEqual([], verdict["divergences"])
        self.assertEqual({"3.9", "3.12", "3.13"}, set(verdict["interpreters"]))
        self.assertEqual(4, verdict["interpreters"]["3.13"]["ids"])
        self.assertEqual(1, verdict["interpreters"]["3.12"]["skips"])

    def test_a_different_skip_reason_names_the_id_and_interpreter(self):
        code, verdict, human = self.run_main(self.three(py313={1: {"reasons": {SKIP_ID: "Linux only"}}}))
        self.assertEqual((1, "divergent"), (code, verdict["verdict"]))
        self.assertEqual([("3.13", SKIP_ID, "outcome")],
                         [(row["interpreter"], row["test_id"], row["kind"]) for row in verdict["divergences"]])
        self.assertIn("Linux only", json.dumps(verdict["divergences"]))
        self.assertIn(SKIP_ID, human)

    def test_a_missing_id_names_the_id_and_interpreter(self):
        specs = self.three()
        target = self.root / "3.12" / "shard-2" / "final.json"
        planted = json.loads(target.read_text(encoding="utf-8"))
        planted["aggregate"]["selected_ids"].remove(LAST_ID)
        planted["aggregate"]["events"] = [row for row in planted["aggregate"]["events"]
                                          if row["test_id"] != LAST_ID]
        target.write_text(json.dumps(planted), encoding="utf-8")
        code, verdict, _ = self.run_main(specs)
        self.assertEqual((1, "divergent"), (code, verdict["verdict"]))
        self.assertEqual([("3.12", LAST_ID, "missing_id")],
                         [(row["interpreter"], row["test_id"], row["kind"]) for row in verdict["divergences"]])

    def test_an_extra_failure_names_the_id_and_interpreter(self):
        code, verdict, human = self.run_main(self.three(py39={1: {"failed": (PLAIN_ID,)}}))
        self.assertEqual((1, "divergent"), (code, verdict["verdict"]))
        rows = [(row["interpreter"], row["test_id"]) for row in verdict["divergences"]]
        self.assertEqual([("3.12", PLAIN_ID), ("3.13", PLAIN_ID)], rows)
        self.assertEqual(1, verdict["interpreters"]["3.9"]["failures"])
        self.assertIn("failure", human)

    def test_a_different_head_refuses_because_cross_sha_is_not_parity(self):
        code, verdict, human = self.run_main(self.three(py312={2: {"head": OTHER_HEAD}}))
        self.assertEqual((2, "refused"), (code, verdict["verdict"]))
        self.assertIn("3.12", verdict["reason"])
        self.assertIn(OTHER_HEAD, verdict["reason"])
        self.assertIn("refused", human)

    def test_an_incomplete_shard_set_refuses(self):
        specs = self.three()
        (self.root / "3.13" / "shard-2" / "final.json").unlink()
        code, verdict, _ = self.run_main(specs)
        self.assertEqual((2, "refused"), (code, verdict["verdict"]))
        self.assertIn("3.13", verdict["reason"])

    def test_an_unfinished_receipt_or_mixed_interpreter_or_empty_glob_refuses(self):
        code, verdict, _ = self.run_main(self.three(py39={1: {"status": "planned"}}))
        self.assertEqual((2, "refused"), (code, verdict["verdict"]))
        self.assertIn("status", verdict["reason"])
        mixed = [self.plant("mixed", "3.12.13", {2: {"version": "3.13.18"}}),
                 self.plant("base", "3.9.25")]
        code, verdict, _ = self.run_main(mixed)
        self.assertEqual((2, "refused"), (code, verdict["verdict"]))
        self.assertIn("mixed", verdict["reason"])
        code, verdict, _ = self.run_main(["3.9=%s" % (self.root / "absent" / "*.json"), mixed[1]])
        self.assertEqual((2, "refused"), (code, verdict["verdict"]))

    def test_subtest_counts_are_reported_but_never_decide_the_verdict(self):
        specs = [self.plant("3.9", "3.9.25", {2: {"subtests": 3}}),
                 self.plant("3.12", "3.12.13", {2: {"subtests": 1}})]
        code, verdict, human = self.run_main(specs)
        self.assertEqual((0, "parity"), (code, verdict["verdict"]))
        self.assertEqual([{"test_id": SUB_ID, "counts": {"3.9": 3, "3.12": 1}, "known": None}],
                         verdict["subtest_counts"])
        self.assertIn("UNEXPLAINED", human)

    def test_the_three_known_subtest_divergences_are_named(self):
        known = self.module.KNOWN_SUBTEST_DIVERGENCES
        self.assertEqual(3, len(known))
        self.assertIn("FLOATI-EXPORT-TOKENIZE-STABLE-1", known[EXPORT_ID])
        self.assertTrue(any("_accessor" in note for note in known.values()))
        self.assertTrue(any("contention" in note for note in known.values()))

    def test_event_vocabulary_matches_the_native_runner(self):
        runner = importlib.import_module("scripts.parallel_plan")
        self.assertEqual(runner._EVENT_KINDS, self.module.EVENT_KINDS)
        self.assertEqual(runner._FAILURE_KINDS, self.module.FAILURE_KINDS)

    def test_command_line_prints_json_verdict_and_exits_by_verdict(self):
        specs = self.three(py313={1: {"reasons": {SKIP_ID: "Linux only"}}})
        completed = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--head", HEAD, "--shards", "2"] + specs,
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(1, completed.returncode, completed.stderr)
        self.assertEqual("divergent", json.loads(completed.stdout)["verdict"])
        self.assertIn("3.13", completed.stderr)


if __name__ == "__main__":
    unittest.main()
