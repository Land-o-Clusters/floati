"""Measured scheduling hints never change the discovered test population."""

import hashlib
import importlib.util
import copy
import json
from pathlib import Path
import unittest


_SPEC = importlib.util.spec_from_file_location(
    "parallel_profile", Path(__file__).resolve().parents[1] / "scripts/parallel_profile.py"
)
_PROFILE = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_PROFILE)


class ProfileWeightsTests(unittest.TestCase):
    def setUp(self):
        self.census = {
            "ids": ["a", "b", "new"],
            "units": [{"key": "ab", "ids": ["a", "b"]},
                      {"key": "new", "ids": ["new"]}],
        }

    def test_profile_costs_cover_units_without_changing_population(self):
        data = b"test_id,seconds\na,2\nb,3\nold,8\n"
        weights, evidence = _PROFILE.profile_weights(data, self.census)
        self.assertEqual(weights, {"ab": 5.0, "new": 2.5})
        self.assertEqual(evidence["matched_ids"], 2)
        self.assertEqual(evidence["unmatched_population_ids"], ["new"])
        self.assertEqual(evidence["unused_profile_ids"], ["old"])
        self.assertEqual(evidence["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(self.census["ids"], ["a", "b", "new"])

    def test_repeated_alias_measurements_use_maximum_not_sum(self):
        weights, evidence = _PROFILE.profile_weights(
            b"test_id,seconds\na,2\na,4\nb,3\n", self.census
        )
        self.assertEqual(weights, {"ab": 7.0, "new": 3.5})
        self.assertEqual(evidence["repeated_rows"], 1)
        self.assertEqual(evidence["duplicate_policy"], "maximum per exact test ID")

    def test_profile_with_no_matching_ids_refuses(self):
        with self.assertRaisesRegex(ValueError, "no matching"):
            _PROFILE.profile_weights(b"test_id,seconds\nold,2\n", self.census)

    def test_invalid_or_missing_durations_refuse(self):
        for duration in ("nan", "inf", "-1", "", "fast"):
            with self.subTest(duration=duration):
                with self.assertRaisesRegex(ValueError, "duration"):
                    _PROFILE.profile_weights(
                        ("test_id,seconds\na," + duration + "\n").encode(), self.census
                    )

    def test_missing_columns_empty_ids_and_empty_profile_refuse(self):
        for data in (b"id,time\na,2\n", b"test_id,seconds\n,2\n", b"test_id,seconds\n"):
            with self.subTest(data=data):
                with self.assertRaises(ValueError):
                    _PROFILE.profile_weights(data, self.census)

    def test_zero_duration_remains_a_valid_measurement(self):
        weights, evidence = _PROFILE.profile_weights(
            b"test_id,seconds\na,0\nb,0\n", self.census
        )
        self.assertEqual(weights, {"ab": 0.0, "new": 0.0})
        self.assertEqual(evidence["fallback_seconds"], 0.0)

    def test_malformed_csv_shape_and_quoting_refuse(self):
        for data in (
            b"test_id,seconds,seconds\na,bad,2\n",
            b"test_id,seconds\na,2,unclaimed\n",
            b"test_id,seconds,detail\na,2\n",
            b'test_id,seconds\na,"2\n',
        ):
            with self.subTest(data=data):
                with self.assertRaisesRegex(ValueError, "profile|CSV"):
                    _PROFILE.profile_weights(data, self.census)

    def test_canonical_profile_is_order_independent_and_rejects_bad_measurements(self):
        self.assertTrue(callable(getattr(_PROFILE, 'profile_csv', None)),
                        'completed runs need the existing canonical CSV producer')
        self.assertEqual(b'test_id,seconds\na,2.0\nb,0.0\n',
                         _PROFILE.profile_csv({'b': 0.0, 'a': 2.0}))
        for durations in ({'a': -1}, {'a': float('nan')}, {'a': True}, {'': 1}):
            with self.subTest(durations=durations), self.assertRaises(ValueError):
                _PROFILE.profile_csv(durations)

    def test_unmeasured_units_spread_without_changing_population(self):
        from scripts.parallel_plan import make_plan
        ids = ['m.C%d.test_one' % i for i in range(9)]
        census = {'ids': ids, 'units': [
            {'key': test_id, 'ids': [test_id], 'classes': [test_id.rsplit('.', 1)[0]],
             'serial_reason': None} for test_id in ids],
            'membership': {test_id: {'class': test_id.rsplit('.', 1)[0],
                                    'module': 'm', 'origin': 'm'} for test_id in ids}}
        import json
        census['population_digest'] = hashlib.sha256(json.dumps(
            ids, separators=(',', ':')).encode()).hexdigest()
        original = copy.deepcopy(census)
        for seconds in (0, 2):
            with self.subTest(seconds=seconds):
                weights, audit = _PROFILE.profile_weights(
                    ('test_id,seconds\n%s,%s\n' % (ids[0], seconds)).encode(), census)
                plan = make_plan(census, 3, weights)
                self.assertEqual([3, 3, 3], [len(a['ids']) for a in plan['assignments']])
                self.assertEqual(ids[1:], audit['unmatched_population_ids'])
                self.assertEqual(original, census)

    def test_completed_timings_rebalance_a_stale_profile_without_losing_ids(self):
        import json
        from scripts.parallel_plan import make_plan
        self.assertTrue(callable(getattr(_PROFILE, 'profile_csv', None)),
                        'refresh must reuse canonical measured profile production')
        ids = ['m.C%02d.test_one' % i for i in range(64)]
        census = {'ids': ids, 'units': [
            {'key': tid, 'ids': [tid], 'classes': [tid.rsplit('.', 1)[0]],
             'serial_reason': None} for tid in ids],
            'membership': {tid: {'class': tid.rsplit('.', 1)[0],
                                 'module': 'm', 'origin': 'm'} for tid in ids},
            'population_digest': hashlib.sha256(json.dumps(
                ids, separators=(',', ':')).encode()).hexdigest()}
        durations = {tid: 1.6 if i % 8 == 0 else 1.0 for i, tid in enumerate(ids)}
        current, _ = _PROFILE.profile_weights(_PROFILE.profile_csv(durations), census)
        stale, _ = _PROFILE.profile_weights(
            _PROFILE.profile_csv(dict.fromkeys(ids, 1.0)), census)
        plans = [make_plan(census, 8, weights) for weights in (stale, current)]
        ratios = []
        for plan in plans:
            loads = [sum(current[key] for key in a['unit_keys']) for a in plan['assignments']]
            ratios.append(max(loads) / (sum(loads) / len(loads)))
            self.assertEqual(census['population_digest'], plan['population_digest'])
            self.assertCountEqual(ids, [tid for a in plan['assignments'] for tid in a['ids']])
        self.assertGreater(ratios[0], 1.45)
        self.assertLessEqual(ratios[1], 1.15)

    def test_completed_profile_requires_consistent_receipts_and_measured_started_ids(self):
        from tests.harbor_parallel_plan import census, receipt
        from scripts.parallel_plan import make_plan, reconcile
        self.assertTrue(callable(getattr(_PROFILE, 'completed_durations', None)),
                        'profile refresh must validate completed-run timing evidence')
        population = census()
        plan = make_plan(population, 2)
        results = [receipt(a) for a in plan['assignments']]
        for result in results:
            result.update(source={'head': 'source'}, interpreter={'executable': 'python'},
                          test_durations=dict.fromkeys(result['started_ids'], 1.0))
        report = {'mode': 'run', 'status': 'complete', 'cleanup': {'successful': True},
                  'source': {'head': 'source'}, 'interpreter': {'executable': 'python'},
                  'census': population, 'plan': plan, 'results': results,
                  'aggregate': reconcile(population, plan, results), 'successful': True}
        population.update(source=report['source'], interpreter=report['interpreter'])
        self.assertEqual(dict.fromkeys(population['ids'], 1.0),
                         _PROFILE.completed_durations(report))
        # A fully observed failed run is still timing evidence.
        failed = copy.deepcopy(report)
        failed['results'][0]['events'][0]['kind'] = 'failure'
        failed['results'][0]['successful'] = False
        failed['successful'] = False
        failed['aggregate'] = reconcile(population, plan, failed['results'])
        self.assertEqual(dict.fromkeys(population['ids'], 1.0),
                         _PROFILE.completed_durations(failed))
        mutations = [
            lambda r: r.update(status='interrupted'),
            lambda r: r['cleanup'].update(successful=False),
            lambda r: r['aggregate'].update(tests_run=999),
            lambda r: r['results'][0].update(source={'head': 'foreign'}),
            lambda r: r['results'][0]['test_durations'].update(foreign=1),
            lambda r: r['results'][0]['test_durations'].update({'m.A.a': -1}),
            lambda r: r['results'][0]['test_durations'].update({'m.A.a': True}),
        ]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                damaged = copy.deepcopy(report)
                mutate(damaged)
                with self.assertRaises(ValueError):
                    _PROFILE.completed_durations(damaged)


class PricingVerdictTests(unittest.TestCase):
    """A run says how its workers were priced; a count fallback is never silent."""

    HEAD = "a" * 40

    def setUp(self):
        from tests.harbor_parallel_plan import census
        self.assertTrue(callable(getattr(_PROFILE, "pricing_verdict", None)),
                        "the selector needs an explicit pricing verdict")
        self.census = census()
        self.seconds = {"m.A.a": 1.0, "m.A.b": 2.0, "m.B.a": 4.0, "m.C.a": 0.5, "n.D.a": 3.0}
        self.data = _PROFILE.profile_csv(self.seconds)

    def receipt(self, data=None, **changes):
        value = {"schema": _PROFILE.RECEIPT_SCHEMA, "platform": "darwin",
                 "measured_head": self.HEAD,
                 "population_digest": self.census["population_digest"],
                 "population_count": len(self.census["ids"]), "unmeasured_ids": [],
                 "profile_sha256": hashlib.sha256(self.data if data is None else data).hexdigest()}
        value.update(changes)
        return json.dumps(value).encode()

    def price(self, census=None, data=b"", receipt=b"", ancestor=True, platform="darwin"):
        return _PROFILE.pricing_verdict(
            self.census if census is None else census, platform=platform,
            profile=self.data if data == b"" else data,
            receipt=self.receipt() if receipt == b"" else receipt,
            is_ancestor=lambda head: ancestor if head == self.HEAD else False)

    def test_missing_profile_is_an_explicit_unpriced_verdict(self):
        weights, verdict = self.price(data=None, receipt=None)
        self.assertIsNone(weights)
        self.assertEqual("missing", verdict["verdict"])
        self.assertIs(False, verdict["priced"])
        self.assertEqual("test counts", verdict["weights"])
        self.assertEqual(["no_profile"], verdict["findings"])

    def test_a_receipted_profile_on_its_own_population_is_current(self):
        weights, verdict = self.price()
        self.assertEqual("current", verdict["verdict"], verdict)
        self.assertIs(True, verdict["priced"])
        self.assertEqual("profile seconds", verdict["weights"])
        self.assertEqual([], verdict["findings"])
        self.assertEqual({"A": 3.0, "B": 4.0, "C": 0.5, "D": 3.0}, weights)
        self.assertEqual([], verdict["coverage"]["unpriced_ids"])
        self.assertEqual([], verdict["coverage"]["unused_ids"])

    def test_foreign_profiles_are_refused_and_still_name_their_gaps(self):
        removed = _PROFILE.profile_csv({k: v for k, v in self.seconds.items() if k != "m.B.a"})
        other = hashlib.sha256(b'["other.Population.test"]').hexdigest()
        cases = {
            "another_platform": dict(receipt=self.receipt(platform="linux")),
            "another_population_digest": dict(receipt=self.receipt(population_digest=other)),
            "bytes_not_receipted": dict(data=removed),
            "head_outside_this_history": dict(ancestor=False),
            "head_unprovable": dict(ancestor=None),
            "unreadable_receipt": dict(receipt=b"{"),
            "unknown_schema": dict(receipt=self.receipt(schema="other/9")),
            "no_matching_rows": dict(data=b"test_id,seconds\nold.Gone.test,2\n", receipt=None),
            "malformed_rows": dict(data=b"test_id,seconds\nm.A.a,nan\n", receipt=None),
        }
        for name, case in cases.items():
            with self.subTest(name=name):
                weights, verdict = self.price(**case)
                self.assertIsNone(weights)
                self.assertEqual("foreign", verdict["verdict"], verdict)
                self.assertIs(False, verdict["priced"])
                self.assertEqual("test counts", verdict["weights"])
                self.assertTrue(verdict["findings"])
        _, verdict = self.price(data=removed)
        self.assertEqual(["m.B.a"], verdict["coverage"]["unpriced_ids"])
        self.assertIn("bytes_not_receipted", verdict["findings"])

    def test_a_moved_population_reads_partial_and_lists_new_and_unused_ids(self):
        moved = copy.deepcopy(self.census)
        moved["ids"] = ["m.A.a", "m.A.b", "m.B.a", "m.E.a", "n.D.a"]
        moved["units"][2] = {"key": "E", "ids": ["m.E.a"], "classes": ["m.E"],
                             "serial_reason": None}
        moved["population_digest"] = hashlib.sha256(json.dumps(
            moved["ids"], separators=(",", ":")).encode()).hexdigest()
        weights, verdict = self.price(census=moved)
        self.assertEqual("partial", verdict["verdict"], verdict)
        self.assertIs(True, verdict["priced"])
        self.assertEqual(["m.E.a"], verdict["coverage"]["new_ids"])
        self.assertEqual(["m.C.a"], verdict["coverage"]["unused_ids"])
        self.assertIn("population_moved", verdict["findings"])
        self.assertEqual({"A", "B", "E", "D"}, set(weights))

    def test_a_profile_without_a_receipt_is_used_but_never_current(self):
        weights, verdict = self.price(receipt=None)
        self.assertEqual("unbound", verdict["verdict"], verdict)
        self.assertIs(True, verdict["priced"])
        self.assertIsNotNone(weights)
        self.assertIn("no_receipt", verdict["findings"])

    def test_an_unchanged_id_made_expensive_reads_stale(self):
        _, current = self.price()
        measured = dict(self.seconds, **{"m.B.a": 9.0, "m.C.a": 1.4})
        verdict = _PROFILE.drift_verdict(current, self.data, self.census, measured)
        self.assertEqual("stale", verdict["verdict"])
        self.assertIs(True, verdict["priced"])
        # m.C.a doubled but by less than the floor: load noise, not a stale price.
        self.assertEqual([{"test_id": "m.B.a", "priced_seconds": 4.0, "measured_seconds": 9.0}],
                         verdict["drift"]["expensive"])
        self.assertIn("expensive_ids", verdict["findings"])
        self.assertEqual("current", current["verdict"])
        steady = _PROFILE.drift_verdict(current, self.data, self.census, self.seconds)
        self.assertEqual("current", steady["verdict"])
        self.assertEqual([], steady["drift"]["expensive"])
        # A refused profile keeps its word and still names the drift it read.
        _, foreign = self.price(ancestor=False)
        refused = _PROFILE.drift_verdict(foreign, self.data, self.census, measured)
        self.assertEqual("foreign", refused["verdict"])
        self.assertEqual(["m.B.a"], [row["test_id"] for row in refused["drift"]["expensive"]])

    def test_balance_meets_five_percent_of_the_mean_or_the_indivisible_floor(self):
        from scripts.parallel_plan import make_plan
        weights, _ = self.price()
        plan = make_plan(self.census, 2, weights)
        balance = _PROFILE.balance_verdict(plan, weights)
        self.assertEqual(4.0, balance["max_parallel_seconds"])
        self.assertEqual(4.0, balance["floor_seconds"])
        self.assertIs(True, balance["met"])
        lopsided = {"A": 3.0, "B": 0.1, "C": 0.1, "D": 3.0}
        plan = make_plan(self.census, 2, lopsided)
        self.assertIs(True, _PROFILE.balance_verdict(plan, lopsided)["met"])
        plan["assignments"][0]["unit_keys"], plan["assignments"][1]["unit_keys"] = (
            ["A", "B", "C"], [])
        balance = _PROFILE.balance_verdict(plan, {"A": 3.0, "B": 1.0, "C": 1.0, "D": 3.0})
        self.assertIs(False, balance["met"])
        self.assertEqual(0.05, balance["tolerance"])

    def test_receipt_binds_bytes_population_head_and_platform_without_paths(self):
        from tests.harbor_parallel_plan import census, receipt
        from scripts.parallel_plan import make_plan, reconcile
        population = census()
        plan = make_plan(population, 2)
        results = [receipt(a) for a in plan["assignments"]]
        identity = {"executable": "\x2fUsers/somebody/python3", "version": "3.9.6 (default)",
                    "platform": "macOS-15.2-arm64-arm-64bit", "implementation": "cpython"}
        source = {"head": self.HEAD, "digest": "d" * 64, "tracked_files": 9}
        for result in results:
            result.update(source=source, interpreter=identity,
                          test_durations=dict.fromkeys(result["started_ids"][1:], 1.0))
        population.update(source=source, interpreter=identity)
        report = {"mode": "run", "status": "complete", "cleanup": {"successful": True},
                  "source": source, "interpreter": identity, "census": population,
                  "plan": plan, "results": results, "workers": 2,
                  "aggregate": reconcile(population, plan, results), "successful": True,
                  "wall_seconds": 12.5, "final_path": "\x2fprivate/tmp/out/final.json",
                  "load_average": {"start": [1.0, 2.0, 3.0], "end": [2.0, 2.0, 3.0]}}
        durations = _PROFILE.completed_durations(report)
        data = _PROFILE.profile_csv(durations)
        raw = _PROFILE.profile_receipt(report, data, durations, b"final")
        self.assertEqual(raw, _PROFILE.profile_receipt(report, data, durations, b"final"))
        value = json.loads(raw)
        self.assertEqual("darwin", value["platform"])
        self.assertEqual(self.HEAD, value["measured_head"])
        self.assertEqual(population["population_digest"], value["population_digest"])
        self.assertEqual(hashlib.sha256(data).hexdigest(), value["profile_sha256"])
        self.assertEqual(sorted(set(population["ids"]) - set(durations)), value["unmeasured_ids"])
        def strings(item):
            if isinstance(item, dict):
                return [text for child in item.values() for text in strings(child)]
            if isinstance(item, list):
                return [text for child in item for text in strings(child)]
            return [item] if isinstance(item, str) else []
        self.assertEqual([], [text for text in strings(value) if text.startswith("/")])
        for private in ("somebody", "\x2fprivate/tmp", "final.json"):
            self.assertNotIn(private, raw.decode())
        # The receipt it writes prices its own population as current.
        census_only = {key: population[key] for key in ("ids", "units", "population_digest")}
        _, verdict = _PROFILE.pricing_verdict(census_only, platform="darwin", profile=data,
                                              receipt=raw, is_ancestor=lambda head: True)
        self.assertEqual("current", verdict["verdict"], verdict)
        linux = copy.deepcopy(report)
        for item in [linux, linux["census"], *linux["results"]]:
            item["interpreter"] = dict(identity, platform="Linux-6.8.0-x86_64-with-glibc2.39")
        self.assertEqual("linux", json.loads(_PROFILE.profile_receipt(
            linux, data, durations, b"final"))["platform"])
        unknown = copy.deepcopy(report)
        unknown["interpreter"] = dict(identity, platform="Plan9-4")
        with self.assertRaisesRegex(ValueError, "platform"):
            _PROFILE.profile_receipt(unknown, data, durations, b"final")
