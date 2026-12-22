#!/usr/bin/env python3
"""Compare native shard receipts from several interpreters at one commit.

Usage:
    interpreter_parity.py --head SHA --shards N LABEL=GLOB LABEL=GLOB [...]

Each LABEL=GLOB names one interpreter's complete shard set of `final.json`
receipts written by scripts/test-parallel.py. The first label is the baseline.

The verdict is decided by three things only: the selected test IDs, each
test's non-subtest outcomes (kind and skip reason) and every failure kind,
including subtest failures. Subtest success counts are reported per test as
information and never decide the verdict. Blind spot: a test that returns
early without a subtest or a skip is a plain success, indistinguishable from
a test that ran its body.

Exit 0 parity, 1 divergent, 2 refused (receipts that cannot be compared).
Prints the JSON verdict on stdout and a human diff on stderr.
"""

import argparse
from collections import Counter
import glob
import json
import sys

# Mirrors scripts/parallel_plan.py; tests pin the two vocabularies equal.
EVENT_KINDS = frozenset({
    "success", "failure", "error", "skip", "expected_failure",
    "unexpected_success", "subtest_success", "subtest_failure",
    "subtest_error", "fixture_error", "fixture_skip",
})
FAILURE_KINDS = frozenset({
    "failure", "error", "unexpected_success", "subtest_failure",
    "subtest_error", "fixture_error",
})
SKIP_KINDS = frozenset({"skip", "fixture_skip"})

# Subtest-count differences already explained at harbor f1c3030e0.
KNOWN_SUBTEST_DIVERGENCES = {
    "tests.test_export_public.ExportPublicTests."
    "test_runtime_contract_source_pins_survive_public_adaptation":
        "product, own row FLOATI-EXPORT-TOKENIZE-STABLE-1: tokenize.untokenize "
        "keeps backslash-continuation whitespace only on newer CPython patch "
        "releases, so the exporter rewrites fewer files there",
    "tests.test_bus_epoch_probe.EpochProbeReadOpenTests."
    "test_path_accessor_class_and_instance_replacements_retain_complete_capture":
        "interpreter: pathlib.Path._accessor was removed in CPython 3.11, so the "
        "test takes its asserted absent branch with no subtests",
    "tests.test_gauntlet_concurrency.ConcurrentWriterGauntletTests."
    "test_twelve_owner_built_runs_keep_per_run_projection_and_ids_distinct_under_contention":
        "by design: one subtest per writer that won under contention, so the "
        "count varies with timing",
}


class Refusal(Exception):
    pass


def load_set(label, pattern, head, shards):
    """Return (ids, outcomes, subtests, versions) for one complete shard set."""
    paths = sorted(glob.glob(pattern))
    if not paths:
        raise Refusal("%s: no receipt matches %s" % (label, pattern))
    ids, outcomes, subtests = Counter(), {}, Counter()
    indices, digests, versions = [], set(), set()
    for path in paths:
        with open(path, encoding="utf-8") as stream:
            report = json.load(stream)
        where = "%s: %s" % (label, path)
        if report.get("status") != "complete":
            raise Refusal("%s: status %r is not complete" % (where, report.get("status")))
        if report["source"]["head"] != head:
            raise Refusal("%s: head %s is not %s; cross-commit comparison is not parity"
                          % (where, report["source"]["head"], head))
        shard = report["shard"]
        if shard["count"] != shards:
            raise Refusal("%s: shard count %r is not %d" % (where, shard["count"], shards))
        indices.append(shard["index"])
        digests.add(shard["population_digest"])
        versions.add(report["interpreter"]["version"].split()[0])
        ids.update(report["aggregate"]["selected_ids"])
        for event in report["aggregate"]["events"]:
            kind, test_id = event["kind"], event["test_id"]
            if kind not in EVENT_KINDS:
                raise Refusal("%s: unknown event kind %r for %s" % (where, kind, test_id))
            if kind == "subtest_success":
                subtests[test_id] += 1
            else:
                outcomes.setdefault(test_id, Counter())[(kind, event.get("reason"))] += 1
    if sorted(indices) != list(range(1, shards + 1)):
        raise Refusal("%s: shard indices %s are not exactly 1..%d" % (label, sorted(indices), shards))
    if len(digests) != 1:
        raise Refusal("%s: shards disagree on the population digest" % label)
    if len(versions) != 1:
        raise Refusal("%s: receipts come from mixed interpreters %s" % (label, sorted(versions)))
    duplicated = sorted(test_id for test_id, count in ids.items() if count > 1)
    if duplicated:
        raise Refusal("%s: test ID selected twice: %s" % (label, duplicated[0]))
    return set(ids), outcomes, subtests, versions.pop()


def describe(outcome):
    if not outcome:
        return "no outcome"
    return ", ".join("%s%s%s" % (kind, "" if reason is None else " %r" % reason,
                                 "" if count == 1 else " x%d" % count)
                     for (kind, reason), count in sorted(outcome.items(), key=str))


def compare(sets):
    """sets: list of (label, ids, outcomes, subtests, version); first is the baseline."""
    base_label, base_ids, base_outcomes = sets[0][0], sets[0][1], sets[0][2]
    divergences = []
    for label, ids, outcomes, _subtests, _version in sets[1:]:
        for test_id in sorted(base_ids - ids):
            divergences.append({"interpreter": label, "baseline": base_label,
                                "test_id": test_id, "kind": "missing_id"})
        for test_id in sorted(ids - base_ids):
            divergences.append({"interpreter": label, "baseline": base_label,
                                "test_id": test_id, "kind": "extra_id"})
        for test_id in sorted(base_ids & ids):
            left, right = base_outcomes.get(test_id, Counter()), outcomes.get(test_id, Counter())
            if left != right:
                divergences.append({"interpreter": label, "baseline": base_label,
                                    "test_id": test_id, "kind": "outcome",
                                    "baseline_outcome": describe(left),
                                    "outcome": describe(right)})
    subtest_rows = []
    for test_id in sorted(set().union(*(row[3] for row in sets))):
        counts = {row[0]: row[3][test_id] for row in sets}
        if len(set(counts.values())) > 1:
            subtest_rows.append({"test_id": test_id, "counts": counts,
                                 "known": KNOWN_SUBTEST_DIVERGENCES.get(test_id)})
    summary = {}
    for label, ids, outcomes, subtests, version in sets:
        kinds = Counter(kind for outcome in outcomes.values() for (kind, _reason) in outcome.elements())
        summary[label] = {"version": version, "ids": len(ids),
                          "skips": sum(kinds[kind] for kind in SKIP_KINDS),
                          "failures": sum(kinds[kind] for kind in FAILURE_KINDS),
                          "subtest_successes": sum(subtests.values())}
    return {"verdict": "divergent" if divergences else "parity", "baseline": base_label,
            "interpreters": summary, "divergences": divergences, "subtest_counts": subtest_rows}


def human(verdict):
    lines = ["%s: %s" % (verdict["verdict"].upper(), ", ".join(
        "%s=%s ids %d skips %d failures %d" % (label, row["version"], row["ids"], row["skips"], row["failures"])
        for label, row in verdict["interpreters"].items()))]
    for row in verdict["divergences"]:
        detail = ""
        if row["kind"] == "outcome":
            detail = ": %s on %s, %s on %s" % (row["baseline_outcome"], row["baseline"],
                                                row["outcome"], row["interpreter"])
        lines.append("DIVERGENT %s %s %s%s" % (row["interpreter"], row["kind"], row["test_id"], detail))
    for row in verdict["subtest_counts"]:
        lines.append("subtests (informational) %s %s: %s" % (
            row["test_id"], json.dumps(row["counts"]), row["known"] or "UNEXPLAINED"))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--head", required=True)
    parser.add_argument("--shards", required=True, type=int)
    parser.add_argument("sets", nargs="+", metavar="LABEL=GLOB")
    args = parser.parse_args(argv)
    try:
        if len(args.sets) < 2 or any("=" not in spec for spec in args.sets):
            raise Refusal("give at least two LABEL=GLOB sets")
        labels = [spec.split("=", 1)[0] for spec in args.sets]
        if len(set(labels)) != len(labels):
            raise Refusal("labels repeat: %s" % labels)
        sets = []
        for spec in args.sets:
            label, pattern = spec.split("=", 1)
            sets.append((label,) + load_set(label, pattern, args.head, args.shards))
    except (Refusal, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        verdict = {"verdict": "refused", "reason": "%s: %s" % (type(exc).__name__, exc)}
        print(json.dumps(verdict, sort_keys=True))
        print("refused: %s" % verdict["reason"], file=sys.stderr)
        return 2
    verdict = compare(sets)
    verdict["head"] = args.head
    print(json.dumps(verdict, indent=1, sort_keys=True))
    print(human(verdict), file=sys.stderr)
    return 0 if verdict["verdict"] == "parity" else 1


if __name__ == "__main__":
    sys.exit(main())
