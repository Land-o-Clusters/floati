"""TEST-DUPLICATE-REPORT-1: prior owners of every new or changed test binding.

Each planted case must be listed, each false-positive control must not be a
duplicate-candidate, and a partial population or stale index must report
review-required. The report reads source only and never edits the tree.
"""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from tests import test_test_cost_gate as cost_gate_tests
from tests.test_test_hygiene import duplicate_test_methods, file_scoped_duplicate_test_names

ROOT = Path(__file__).resolve().parents[1]


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ALPHA = (
    "import unittest\n"
    "from tests.helpers import make_value\n"
    "\n"
    "\n"
    "class AlphaTests(unittest.TestCase):\n"
    "    def setUp(self):\n"
    "        self.value = make_value()\n"
    "\n"
    "    def test_value(self):\n"
    "        self.assertEqual(1, self.value)\n"
    "\n"
    "    def test_other(self):\n"
    "        self.assertTrue(self.value)\n"
)
BASE = {
    "tests/__init__.py": "",
    "tests/helpers.py": "def make_value():\n    return 1\n",
    "tests/test_alpha.py": ALPHA,
}
ALPHA_IDS = ("tests.test_alpha.AlphaTests.test_other", "tests.test_alpha.AlphaTests.test_value")


def subclass(body="    pass\n", name="ReopenTests"):
    return "from tests import test_alpha\nfrom tests.helpers import make_value\n\n\nclass %s(test_alpha.AlphaTests):\n%s" % (
        name, body)


def standalone(name, setup="        self.value = make_value()\n", extra=""):
    return ("import unittest\nfrom tests.helpers import make_value\n\n\nclass %s(unittest.TestCase):\n"
            "    def setUp(self):\n%s%s\n    def test_value(self):\n        self.assertEqual(1, self.value)\n"
            % (name, setup, extra))


class _Repository(unittest.TestCase):
    def setUp(self):
        self.tool = _load("scripts.test_duplicate_report", "test-duplicate-report.py")
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.git("init", "-q")
        self.base = self.commit(BASE)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture",
                               *args], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for path, text in files.items():
            target = self.root / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        self.git("add", "-A", ".")
        self.git("commit", "-q", "--allow-empty", "-m", "fixture")
        return self.git("rev-parse", "HEAD")

    def review(self, head, base=None, cache=None, **options):
        base_tree = self.tool.Tree(self.root, base or self.base, cache=cache)
        result = self.tool.review(base_tree, self.tool.Tree(self.root, head, cache=cache), **options)
        return {key: value for key, value in result.items() if not key.startswith("_")}

    def owners(self, report, subject_id):
        matches = [s for s in report["subjects"] if s["subject"] == subject_id]
        self.assertEqual(1, len(matches), [s["subject"] for s in report["subjects"]])
        return matches[0]["owners"]

    def assertNoDuplicateCandidate(self, report):
        flagged = [(s["subject"], o["id"]) for s in report["subjects"] for o in s["owners"]
                   if o["verdict"] == "duplicate-candidate"]
        self.assertEqual([], flagged)


class PlantedCaseTests(_Repository):
    def test_an_inherited_rerun_names_its_parent_as_owner(self):
        head = self.commit({"tests/test_beta.py": subclass()})
        report = self.review(head)
        owners = self.owners(report, "tests.test_beta.ReopenTests.test_value")
        self.assertEqual(("tests.test_alpha.AlphaTests.test_value", "inherited", "duplicate-candidate"),
                         (owners[0]["id"], owners[0]["relation"], owners[0]["verdict"]))
        self.assertEqual("review", report["status"])

    def test_a_same_class_shadow_is_an_exact_collision_under_the_hygiene_rule(self):
        shadowed = ALPHA + "\n    def test_value(self):\n        self.assertTrue(True)\n"
        head = self.commit({"tests/test_alpha.py": shadowed})
        report = self.review(head)
        self.assertEqual([{"rule": "class_shadow", "where": "tests/test_alpha.py::AlphaTests::test_value",
                           "detail": 2, "new": True},
                          {"rule": "file_scoped_name", "where": "tests/test_alpha.py::test_value",
                           "detail": [9, 15], "new": True}], report["exact_collisions"])
        # Parity: the existing hygiene fences name the same bindings over the same bytes.
        self.assertEqual(["test_alpha.py::AlphaTests::test_value (defined 2 times)"],
                         duplicate_test_methods(self.root / "tests"))
        self.assertEqual(["test_alpha.py::test_value (lines 9, 15)"],
                         file_scoped_duplicate_test_names(self.root / "tests"))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(1, self.tool.main(["--repo", str(self.root), "--base", self.base, "--head", head]))

    def test_a_renamed_equivalent_in_the_same_class_is_a_duplicate_candidate(self):
        renamed = ALPHA + "\n    def test_value_again(self):\n        self.assertEqual(1, self.value)\n"
        report = self.review(self.commit({"tests/test_alpha.py": renamed}))
        owners = self.owners(report, "tests.test_alpha.AlphaTests.test_value_again")
        self.assertEqual(("tests.test_alpha.AlphaTests.test_value", "equivalent", "duplicate-candidate"),
                         (owners[0]["id"], owners[0]["relation"], owners[0]["verdict"]))

    def test_a_helper_only_change_lists_every_prior_execution_that_reaches_it(self):
        report = self.review(self.commit({"tests/helpers.py": "def make_value():\n    return 1 + 0\n"}))
        helper = [s for s in report["subjects"] if s["kind"] == "helper"]
        self.assertEqual(["tests/helpers.py::make_value"], [s["subject"] for s in helper])
        self.assertEqual(sorted(ALPHA_IDS), sorted(o["id"] for o in helper[0]["owners"]))
        self.assertEqual("review", report["status"])

    def test_a_duplicate_parameter_is_listed(self):
        cases = ALPHA.replace("import unittest\n", "import unittest\n\nCASES = ('a', 'b', 'a')\n") + (
            "\n    def test_cases(self):\n        for value in (1, 2, 2):\n            self.assertTrue(value)\n"
            "\n    def test_table(self):\n        for case in CASES:\n            self.assertTrue(case)\n")
        report = self.review(self.commit({"tests/test_alpha.py": cases}))
        inline = self.owners(report, "tests.test_alpha.AlphaTests.test_cases")
        table = self.owners(report, "tests.test_alpha.AlphaTests.test_table")
        self.assertEqual(("parameter", "duplicate-candidate"), (inline[0]["relation"], inline[0]["verdict"]))
        self.assertIn("2", inline[0]["reason"])
        self.assertIn("'a'", table[0]["reason"])

    def test_a_redundant_setup_override_keeps_the_rerun_a_duplicate(self):
        """The G family: the subclass re-assigns the value its parent already set."""
        body = "    def setUp(self):\n        super().setUp()\n        self.value = make_value()\n"
        report = self.review(self.commit({"tests/test_beta.py": subclass(body)}))
        owners = self.owners(report, "tests.test_beta.ReopenTests.test_value")
        self.assertEqual("duplicate-candidate", owners[0]["verdict"])


class FalsePositiveControlTests(_Repository):
    def test_a_copied_body_under_a_different_class_setup_is_distinct(self):
        report = self.review(self.commit({"tests/test_gamma.py": standalone(
            "GammaTests", setup="        self.value = make_value() * 1\n")}))
        owners = self.owners(report, "tests.test_gamma.GammaTests.test_value")
        self.assertEqual(("equivalent", "distinct"), (owners[0]["relation"], owners[0]["verdict"]))
        self.assertTrue(owners[0]["reason"].startswith("different class setup"), owners[0]["reason"])
        self.assertNoDuplicateCandidate(report)

    def test_a_copied_body_with_a_differing_teardown_is_distinct(self):
        teardown = "\n    def tearDown(self):\n        self.value = None\n"
        report = self.review(self.commit({"tests/test_gamma.py": standalone("GammaTests", extra=teardown)}))
        owners = self.owners(report, "tests.test_gamma.GammaTests.test_value")
        self.assertTrue(owners[0]["reason"].startswith("differing teardown"), owners[0]["reason"])
        self.assertNoDuplicateCandidate(report)

    def test_an_inherited_rerun_under_a_changed_setup_is_distinct(self):
        body = "    def setUp(self):\n        super().setUp()\n        self.value = 2\n"
        report = self.review(self.commit({"tests/test_beta.py": subclass(body)}))
        owners = self.owners(report, "tests.test_beta.ReopenTests.test_value")
        self.assertEqual(("inherited", "distinct"), (owners[0]["relation"], owners[0]["verdict"]))
        self.assertNoDuplicateCandidate(report)

    def test_an_exact_id_reader_keeps_its_rerun_like_g28_and_g36(self):
        reader = 'IDS = ("tests.test_beta.ReopenTests.test_value",)\n'
        report = self.review(self.commit({"tests/test_beta.py": subclass(), "scripts/parity.py": reader}))
        kept = self.owners(report, "tests.test_beta.ReopenTests.test_value")[0]
        self.assertEqual(("distinct", "exact-ID reader scripts/parity.py:1"), (kept["verdict"], kept["reason"]))
        other = self.owners(report, "tests.test_beta.ReopenTests.test_other")[0]
        self.assertEqual("duplicate-candidate", other["verdict"])

    def test_one_check_over_distinct_native_probes_is_distinct_like_hb(self):
        module = ("import unittest\nfrom tests.probe_%s import run_controls\n\n\nclass Probe%sTests(unittest.TestCase):\n"
                  "    @classmethod\n    def setUpClass(cls):\n        cls.results = run_controls()\n\n"
                  "    def test_roll_preserves_states(self):\n        self.assertTrue(self.results)\n")
        report = self.review(self.commit({
            "tests/probe_one.py": "def run_controls():\n    return ['one']\n",
            "tests/probe_two.py": "def run_controls():\n    return ['two']\n",
            "tests/test_probe_one.py": module % ("one", "One"),
            "tests/test_probe_two.py": module % ("two", "Two")}))
        owners = self.owners(report, "tests.test_probe_two.ProbeTwoTests.test_roll_preserves_states")
        self.assertEqual(("equivalent", "distinct"), (owners[0]["relation"], owners[0]["verdict"]))
        self.assertNoDuplicateCandidate(report)

    def test_same_helper_names_with_different_filters_are_not_matched_like_ha_pc_pf(self):
        module = ("import unittest\n\n\nclass %sTests(unittest.TestCase):\n    def rows(self, code):\n"
                  "        return [code]\n\n    def test_no_findings_stays_silent(self):\n"
                  "        self.assertEqual(['%s'], self.rows('%s'))\n")
        report = self.review(self.commit({"tests/test_workers.py": module % ("Worker", "W1", "W1"),
                                          "tests/test_proxy.py": module % ("Proxy", "P1", "P1")}))
        self.assertEqual([], [o for s in report["subjects"] for o in s["owners"]])

    def test_a_body_that_dispatches_on_its_own_name_is_distinct_like_pe(self):
        shards = ALPHA + "".join(
            "\n    def test_ink_shard%s(self):\n        self.assertTrue(self._testMethodName)\n" % n
            for n in ("00", "01"))
        report = self.review(self.commit({"tests/test_alpha.py": shards}))
        owners = self.owners(report, "tests.test_alpha.AlphaTests.test_ink_shard01")
        self.assertEqual(("distinct", "test-name or class dispatch"), (owners[0]["verdict"], owners[0]["reason"]))
        self.assertNoDuplicateCandidate(report)


class CompletenessTests(_Repository):
    def assertReviewRequired(self, report, fragment):
        self.assertEqual("review-required", report["status"])
        self.assertTrue(any(fragment in reason for reason in report["reasons"]), report["reasons"])

    def test_an_unreadable_load_tests_is_review_required(self):
        adapter = ALPHA + "\n\ndef load_tests(loader, tests, pattern):\n    return loader.loadTestsFromName('x')\n"
        self.assertReviewRequired(self.review(self.commit({"tests/test_alpha.py": adapter})), "loadTestsFromName")

    def test_an_unknown_test_base_is_review_required(self):
        module = "from vendor.testing import FancyTestCase\n\n\nclass FancyTests(FancyTestCase):\n    pass\n"
        self.assertReviewRequired(self.review(self.commit({"tests/test_fancy.py": module})), "unknown base")

    def test_a_fixture_reached_through_dynamic_attributes_is_unresolved_never_distinct(self):
        """An unknown resolution is review-required: setUp binds state through setattr(self, name)."""
        body = ("    def setUp(self):\n        super().setUp()\n        name = 'value'\n"
                "        setattr(self, name, make_value())\n")
        report = self.review(self.commit({"tests/test_beta.py": subclass(body)}))
        owners = self.owners(report, "tests.test_beta.ReopenTests.test_value")
        self.assertEqual(("inherited", "unresolved"), (owners[0]["relation"], owners[0]["verdict"]))
        self.assertReviewRequired(report, "owner verdicts unresolved")

    def test_a_reader_naming_up_to_200_ids_selects_them_and_201_is_a_population_record(self):
        """POPULATION_RECORD is an ESTIMATE; pin it at both edges (M2-08)."""
        self.assertEqual(200, self.tool.POPULATION_RECORD)
        for count, selects in ((199, True), (200, True), (201, False)):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as folder:
                ids = ["tests.test_many.ManyTests.test_%03d" % n for n in range(count)]
                (Path(folder) / "reader.py").write_text("IDS = %r\n" % (ids,), encoding="utf-8")
                readers = self.tool.exact_readers(self.tool.Tree(None, directory=folder), set(ids))
                self.assertEqual(count if selects else 0, len(readers))
                if selects:
                    self.assertEqual("reader.py:1", readers[ids[-1]])

    def test_an_unparseable_test_module_is_review_required(self):
        self.assertReviewRequired(self.review(self.commit({"tests/test_broken.py": "class (:\n"})), "unparseable")

    def test_a_static_census_that_misses_a_native_id_is_review_required(self):
        head = self.commit({})
        report = self.review(head, head_population=dict.fromkeys(ALPHA_IDS + ("tests.test_x.X.test_y",), 0.1))
        self.assertReviewRequired(report, "1 missing")
        self.assertEqual("clean", self.review(head, head_population=dict.fromkeys(ALPHA_IDS, 0.1))["status"])

    def test_an_empty_population_is_never_clean(self):
        self.assertReviewRequired(self.review(self.commit({"tests/test_alpha.py": None})), "empty")

    def cache(self):
        cache = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, cache)
        return str(cache)

    def test_a_stale_index_entry_is_review_required_and_a_clean_run_is_not(self):
        cache = self.cache()
        head = self.commit({"tests/test_beta.py": subclass()})
        self.assertNotEqual("review-required", self.review(head, cache=cache)["status"])
        for entry in Path(cache).glob("*.json"):  # an index whose bytes no longer match their digest
            document = json.loads(entry.read_text())
            document["summary"]["order"] = []
            entry.write_text(json.dumps(document))
        self.assertReviewRequired(self.review(head, cache=cache), "stale index")
        self.assertNotEqual("review-required", self.review(head)["status"])

    def test_an_incremental_run_agrees_with_a_clean_run(self):
        cache = self.cache()
        self.review(self.base, base=self.base, cache=cache)
        head = self.commit({"tests/test_beta.py": subclass(), "tests/helpers.py": "def make_value():\n    return 2\n"})
        clean = self.review(head)
        self.assertEqual("review", clean["status"])
        self.assertEqual(clean, self.review(head, cache=cache))
        self.assertEqual(clean, self.review(head, cache=cache))

    def test_load_tests_selections_and_draft_adapters_resolve_statically(self):
        draft = "import unittest\n\n\nclass DraftTests(unittest.TestCase):\n    def test_draft(self):\n        pass\n"
        adapter = (
            "import importlib.util\nimport sys\nfrom pathlib import Path\n\n"
            "_ROOT = Path(__file__).parents[1] / 'drafts' / 'night-watch'\n"
            "_PATHS = (_ROOT / 'tests' / 'test_draft.py',)\n\n\n"
            "def _load(path, suffix):\n"
            "    spec = importlib.util.spec_from_file_location(f'floati_draft_{suffix}', path)\n"
            "    module = importlib.util.module_from_spec(spec)\n    sys.path.insert(0, str(_ROOT))\n"
            "    spec.loader.exec_module(module)\n    return module\n\n\n"
            "_MODULES = tuple(_load(path, str(index)) for index, path in enumerate(_PATHS))\n\n\n"
            "def load_tests(loader, tests, pattern):\n"
            "    return unittest.TestSuite(loader.loadTestsFromModule(m) for m in _MODULES)\n")
        selected = ALPHA + ("\n\ndef load_tests(loader, tests, pattern):\n    suite = unittest.TestSuite()\n"
                            "    suite.addTest(AlphaTests('test_value'))\n    return suite\n")
        head = self.commit({"drafts/night-watch/tests/test_draft.py": draft, "tests/test_adapter.py": adapter,
                            "tests/test_alpha.py": selected})
        analysis = self.tool.Analysis(self.tool.Tree(self.root, head))
        self.assertEqual([], analysis.unresolved)
        self.assertEqual(["floati_draft_0.DraftTests.test_draft", "tests.test_alpha.AlphaTests.test_value"],
                         sorted(e["id"] for e in analysis.executions))


class CensusAndSafetyTests(_Repository):
    def test_the_census_counts_inherited_reruns_and_their_cost(self):
        head = self.commit({"tests/test_beta.py": subclass(), "tests/test_gamma.py": subclass(
            "    def setUp(self):\n        self.value = 1\n", "GammaTests")})
        durations = {"tests.test_beta.ReopenTests.test_value": {"D_s": "0.5"},
                     "tests.test_beta.ReopenTests.test_other": {"D_s": "0.25"},
                     "tests.test_gamma.GammaTests.test_value": {"D_s": "1"}}
        result = self.tool.review(None, self.tool.Tree(self.root, head), durations)
        census = self.tool.census(result, durations, ["D_s"])
        self.assertEqual(4, census["executions"])
        self.assertEqual({"D_s": 1.75}, census["seconds"])
        self.assertEqual({"duplicate-candidate": 2, "distinct": 2}, census["verdicts"])

    def test_the_report_never_changes_the_tree(self):
        self.commit({"tests/test_beta.py": subclass(), "tests/test_alpha.py": ALPHA + ALPHA[ALPHA.index("    def test_value"):]})

        def snapshot():
            return {str(p.relative_to(self.root)): hashlib.sha256(p.read_bytes()).hexdigest()
                    for p in sorted(self.root.rglob("*")) if p.is_file() and ".git" not in p.parts}

        before = snapshot()
        with redirect_stdout(io.StringIO()) as output:
            code = self.tool.main(["--repo", str(self.root), "--base", self.base, "--worktree", str(self.root),
                                   "--census"])
        self.assertEqual(1, code)
        self.assertEqual(before, snapshot())
        self.assertEqual("", self.git("status", "--porcelain"))
        text = output.getvalue()
        self.assertNotIn("skip", text.lower())
        self.assertNotIn("delete", text.lower())


class CostGateHookTests(_Repository):
    """The car gate and composition carry the list; only a new exact collision refuses."""

    def setUp(self):
        super().setUp()
        self.gate = _load("scripts.test_cost_gate_duplicates", "test-cost-gate.py")
        self.base = self.commit({"scripts/test-cost-registry.csv": "id,seconds,reason,owner\n",
                                 "scripts/test-cost-allowance.json": '{"train_seconds": 1000}\n'})

    def run_gate(self, mode, head, ids):
        receipt = cost_gate_tests.TestCostGateTests.receipt
        with tempfile.TemporaryDirectory() as folder:
            before, after = Path(folder) / "base.json", Path(folder) / "car.json"
            before.write_text(json.dumps(receipt(self, dict.fromkeys(ALPHA_IDS, 0.1), self.base)))
            after.write_text(json.dumps(receipt(self, dict.fromkeys(ids, 0.1), head)))
            args = [mode, "--baseline", str(before), "--timing", str(after), "--policy-ref", head]
            args += ["--base-ref", self.base, "--car-ref", head] if mode == "car" else ["--car", "c", str(before), str(after)]
            previous, output = Path.cwd(), io.StringIO()
            try:
                os.chdir(self.root)
                with redirect_stdout(output), redirect_stderr(io.StringIO()):
                    code = self.gate.main(args)
            finally:
                os.chdir(previous)
        return code, json.loads(output.getvalue().splitlines()[-1])

    def test_the_car_gate_lists_an_inherited_rerun_without_refusing(self):
        head = self.commit({"tests/test_beta.py": subclass()})
        ids = ALPHA_IDS + ("tests.test_beta.ReopenTests.test_other", "tests.test_beta.ReopenTests.test_value")
        for mode in ("car", "train"):
            with self.subTest(mode=mode):
                code, report = self.run_gate(mode, head, ids)
                review = report["duplicate_review"]
                self.assertEqual("review", review["status"], review["reasons"])
                self.assertIn("tests.test_beta.ReopenTests.test_value", [s["subject"] for s in review["subjects"]])
                self.assertNotIn("exact_test_binding_collision", report["reasons"])
                if mode == "car":
                    self.assertEqual((0, "ok"), (code, report["status"]))

    def test_the_gate_refuses_a_new_exact_collision(self):
        head = self.commit({"tests/test_alpha.py": ALPHA + "\n    def test_value(self):\n        pass\n"})
        code, report = self.run_gate("car", head, ALPHA_IDS)
        self.assertEqual((1, "refused"), (code, report["status"]))
        self.assertIn("exact_test_binding_collision", report["reasons"])

    def test_a_population_the_receipt_does_not_reproduce_is_review_required(self):
        head = self.commit({"tests/test_beta.py": subclass()})
        code, report = self.run_gate("car", head, ALPHA_IDS)
        self.assertEqual("review-required", report["duplicate_review"]["status"])
        self.assertEqual(0, code)


if __name__ == "__main__":
    unittest.main()
