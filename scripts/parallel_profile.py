"""Read advisory native-test timing measurements for partition balancing."""

import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import statistics


def profile_csv(durations: dict) -> bytes:
    """The canonical, deterministic producer shared by references and refresh."""
    if not isinstance(durations, dict):
        raise ValueError('test_durations must be a mapping')
    for test_id, seconds in durations.items():
        if not isinstance(test_id, str) or not test_id.strip():
            raise ValueError('test_durations has an empty test ID')
        if (type(seconds) not in (int, float) or not math.isfinite(seconds)
                or seconds < 0):
            raise ValueError('test_durations must contain finite nonnegative numbers')
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(('test_id', 'seconds'))
    writer.writerows(sorted(durations.items()))
    return stream.getvalue().encode('utf-8')


def completed_durations(report: dict) -> dict:
    """Collect measured methods only, after the native population proof."""
    try:
        from parallel_plan import reconcile
    except ModuleNotFoundError:
        from scripts.parallel_plan import reconcile
    if (report.get('mode') not in ('serial', 'run') or report.get('status') != 'complete'
            or report.get('cleanup', {}).get('successful') is not True):
        raise ValueError('profile requires a completed run with successful cleanup')
    source, interpreter = report.get('source'), report.get('interpreter')
    census, plan, results = report['census'], report['plan'], report['results']
    if (not source or not interpreter or census.get('source') != source
            or census.get('interpreter') != interpreter):
        raise ValueError('profile census identity mismatch')
    aggregate = reconcile(census, plan, results)
    if aggregate != report['aggregate'] or aggregate['successful'] is not report['successful']:
        raise ValueError('profile aggregate mismatch')
    durations = {}
    for result in results:
        if result.get('source') != source or result.get('interpreter') != interpreter:
            raise ValueError('profile worker identity mismatch')
        measured = result.get('test_durations')
        profile_csv(measured)  # Validate IDs and finite nonnegative values once for every worker.
        if set(measured) - set(result['started_ids']):
            raise ValueError('test_durations must name only started IDs')
        if set(measured).intersection(durations):
            raise ValueError('duplicate measured test ID')
        durations.update(measured)
    return durations


def _profile_rows(data: bytes):
    """Parse a profile CSV into its per-ID maximum and its row count."""
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig")), strict=True)
        if reader.fieldnames is None or not {"test_id", "seconds"} <= set(reader.fieldnames):
            raise ValueError("profile requires test_id and seconds columns")
        if len(set(reader.fieldnames)) != len(reader.fieldnames) or any(
            not name.strip() for name in reader.fieldnames
        ):
            raise ValueError("profile has duplicate or empty column names")
        durations = {}
        rows = 0
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("profile row does not match its columns")
            test_id = row.get("test_id")
            if not isinstance(test_id, str) or not test_id.strip():
                raise ValueError("profile has empty test ID")
            try:
                seconds = float(row.get("seconds", ""))
            except (TypeError, ValueError) as exc:
                raise ValueError("profile has invalid duration for " + test_id) from exc
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError("profile has invalid duration for " + test_id)
            durations[test_id] = max(durations.get(test_id, 0.0), seconds)
            rows += 1
    except (UnicodeError, csv.Error) as exc:
        raise ValueError("invalid profile CSV") from exc
    return durations, rows


def profile_weights(data: bytes, census: dict):
    """Produce exact unit weights; measurements never supply test membership.

    Old native discovery can contain repeated imported aliases. Taking the
    maximum observed duration per ID is a conservative scheduling hint, not
    a deduplication of the actual census. Unmeasured current tests receive the
    median of matched per-ID measurements. All assumptions are receipted.
    """
    durations, rows = _profile_rows(data)
    population = set(census["ids"])
    matched = population.intersection(durations)
    if not matched:
        raise ValueError("profile has no matching population IDs")
    fallback = statistics.median(durations[test_id] for test_id in matched)
    weights = {
        unit["key"]: sum(durations.get(test_id, fallback) for test_id in unit["ids"])
        for unit in census["units"]
    }
    evidence = {
        "provenance": "ESTIMATE: historical durations with median fallback",
        "sha256": hashlib.sha256(data).hexdigest(),
        "rows": rows,
        "distinct_profile_ids": len(durations),
        "repeated_rows": rows - len(durations),
        "duplicate_policy": "maximum per exact test ID",
        "matched_ids": len(matched),
        "unmatched_population_ids": sorted(population - matched),
        "unused_profile_ids": sorted(set(durations) - population),
        "fallback_seconds": fallback,
    }
    return weights, evidence


RECEIPT_SCHEMA = "harbor-parallel-profile-receipt/1"
# An ID is stale when it took more than twice its price and at least a
# second more: doubling alone is load noise on sub-second methods.
STALE_RATIO = 2.0
STALE_FLOOR_SECONDS = 1.0
# Nov 27 handoff: the slowest predicted worker is within 5% of the mean, or
# it is the largest indivisible unit and no schedule can do better.
BALANCE_TOLERANCE = 0.05
_FULL_HEAD = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def full_head(value) -> bool:
    return isinstance(value, str) and _FULL_HEAD.fullmatch(value) is not None


def receipt_path(profile: Path) -> Path:
    """The receipt sits beside its CSV: harbor-macos.csv, harbor-macos.receipt.json."""
    return profile.with_suffix(".receipt.json")


def platform_family(description) -> str:
    """Map a run's platform.platform() text to the selector's sys.platform name."""
    text = str(description).lower()
    if text.startswith(("macos", "darwin")):
        return "darwin"
    if text.startswith("linux"):
        return "linux"
    raise ValueError("profile receipt needs a darwin or linux platform, not " + repr(description))


def profile_receipt(report: dict, data: bytes, durations: dict, final_bytes: bytes) -> bytes:
    """A path-free account of the run that measured these bytes.

    It binds the CSV to its platform, measured head and population so the
    selector can tell this profile from a foreign one. No path, log or trace.
    """
    census, interpreter = report["census"], report["interpreter"]
    head = report["source"]["head"]
    if not full_head(head):
        raise ValueError("profile receipt needs the run's full source head")
    load = report.get("load_average")
    version = str(interpreter.get("version", "")).split()
    value = {
        "schema": RECEIPT_SCHEMA,
        "platform": platform_family(interpreter.get("platform")),
        "python": version[0] if version else None,
        "measured_head": head,
        "population_digest": census["population_digest"],
        "population_count": len(census["ids"]),
        "measured_ids": len(durations),
        "unmeasured_ids": sorted(set(census["ids"]) - set(durations)),
        "profile_sha256": hashlib.sha256(data).hexdigest(),
        "run_sha256": hashlib.sha256(final_bytes).hexdigest(),
        "workers": report.get("workers"),
        "successful": report.get("successful"),
        "wall_seconds": report.get("wall_seconds"),
        "load_average": load if isinstance(load, dict) else None,
    }
    return (json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def _receipt_refusals(receipt: bytes, data: bytes, rows: dict, census: dict, platform, is_ancestor):
    """Findings that make a receipted profile foreign, and the receipt if readable."""
    try:
        value = json.loads(receipt.decode("utf-8"))
    except ValueError:
        return ["receipt_unreadable"], None
    if not isinstance(value, dict) or value.get("schema") != RECEIPT_SCHEMA:
        return ["receipt_schema"], None
    unmeasured, count = value.get("unmeasured_ids"), value.get("population_count")
    if (not isinstance(unmeasured, list) or not all(isinstance(item, str) for item in unmeasured)
            or type(count) is not int or not isinstance(value.get("population_digest"), str)):
        return ["receipt_unreadable"], None
    refusals = []
    if value.get("platform") != platform:
        refusals.append("receipt_platform")
    if value.get("profile_sha256") != hashlib.sha256(data).hexdigest():
        refusals.append("bytes_not_receipted")
    if not full_head(value.get("measured_head")) or is_ancestor(value["measured_head"]) is not True:
        refusals.append("head_not_in_history")
    described = set(rows) | set(unmeasured)
    if set(rows) & set(unmeasured) or len(described) != count:
        refusals.append("receipt_contradicts_rows")
    elif (value["population_digest"] != census["population_digest"]
          and described == set(census["ids"])):
        # The rows describe exactly this population, yet the digest names another.
        refusals.append("receipt_contradicts_rows")
    return refusals, value


def pricing_verdict(census: dict, *, platform, profile, receipt, is_ancestor,
                    origin="committed", name=None):
    """Say how a run's units are priced, and refuse a profile this tree did not measure.

    Returns (weights or None, verdict). None means balance by test count, and
    the verdict says so: missing or foreign. A refused profile's coverage is
    still reported, so a removed row is named even when its profile is not used.
    """
    verdict = {"verdict": "missing", "priced": False, "weights": "test counts",
               "origin": origin if profile is not None else None, "profile": name,
               "profile_sha256": hashlib.sha256(profile).hexdigest() if profile is not None else None,
               "findings": ["no_profile"], "coverage": None, "receipt": None}
    if profile is None:
        return None, verdict
    try:
        rows, _ = _profile_rows(profile)
    except ValueError as exc:
        verdict.update(verdict="foreign", findings=["profile_unreadable: " + str(exc)])
        return None, verdict
    present = set(census["ids"])
    if receipt is None:
        refusals, value, findings = [], None, ["no_receipt"]
    else:
        refusals, value = _receipt_refusals(receipt, profile, rows, census, platform, is_ancestor)
        findings = list(refusals)
    unpriced = sorted(present - set(rows))
    explained = set(value["unmeasured_ids"]) if value is not None else set()
    verdict["coverage"] = {
        "population": len(present), "priced_ids": len(present & set(rows)),
        "unpriced_ids": unpriced, "new_ids": sorted(set(unpriced) - explained),
        "unused_ids": sorted(set(rows) - present),
    }
    if value is not None:
        verdict["receipt"] = {key: value.get(key) for key in (
            "platform", "python", "measured_head", "population_digest", "population_count",
            "workers", "load_average")}
    if not present & set(rows):
        refusals.append("no_matching_ids")
        findings.append("no_matching_ids")
    if refusals:
        verdict.update(verdict="foreign", findings=findings)
        return None, verdict
    weights, _ = profile_weights(profile, census)
    if value is not None and value["population_digest"] != census["population_digest"]:
        findings.append("population_moved")
    findings.extend(key for key in ("new_ids", "unused_ids") if verdict["coverage"][key])
    if any(key in findings for key in ("population_moved", "new_ids", "unused_ids")):
        word = "partial"
    else:
        word = "unbound" if receipt is None else "current"
    verdict.update(verdict=word, priced=True, weights="profile seconds", findings=findings)
    return weights, verdict


def drift_verdict(verdict: dict, profile, census: dict, measured: dict) -> dict:
    """After a run, name every priced and still-present ID that cost far more than its price."""
    result = dict(verdict, findings=list(verdict["findings"]))
    rows = {}
    if profile is not None:
        try:
            rows, _ = _profile_rows(profile)
        except ValueError:
            rows = {}
    checked = sorted(set(census["ids"]) & set(rows) & set(measured))
    expensive = [{"test_id": test_id, "priced_seconds": rows[test_id],
                  "measured_seconds": measured[test_id]}
                 for test_id in checked
                 if measured[test_id] > rows[test_id] * STALE_RATIO
                 and measured[test_id] - rows[test_id] >= STALE_FLOOR_SECONDS]
    expensive.sort(key=lambda row: (row["priced_seconds"] - row["measured_seconds"], row["test_id"]))
    result["drift"] = {"ratio": STALE_RATIO, "floor_seconds": STALE_FLOOR_SECONDS,
                       "checked_ids": len(checked), "expensive": expensive}
    if expensive:
        result["findings"].append("expensive_ids")
        if result["priced"]:
            result["verdict"] = "stale"
    return result


def balance_verdict(plan: dict, costs: dict) -> dict:
    """Is the slowest predicted worker within 5% of the mean, or the indivisible floor?"""
    parallel = [item for item in plan["assignments"] if item["phase"] == "parallel"]
    loads = [sum(costs[key] for key in item["unit_keys"]) for item in parallel]
    units = [costs[key] for item in parallel for key in item["unit_keys"]]
    maximum = max(loads, default=0.0)
    mean = sum(loads) / len(loads) if loads else 0.0
    floor = max(units, default=0.0)
    met = (maximum <= mean * (1 + BALANCE_TOLERANCE) or maximum <= floor
           or math.isclose(maximum, floor, rel_tol=1e-9))
    return {"provenance": "ESTIMATE", "workers": len(parallel),
            "max_parallel_seconds": maximum, "mean_parallel_seconds": mean,
            "floor_seconds": floor, "tolerance": BALANCE_TOLERANCE, "met": met}


def _replace(path: Path, data: bytes) -> None:
    import os
    import tempfile
    temporary = None  # Same-directory temporary, then an atomic rename.
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.profile-', delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def main(argv=None):
    """Check a completed run's profile; write only a reviewed candidate digest.

    No discovery, test execution, global profile replacement or qualification.
    The optional baseline is evaluated with the completed run's method costs.
    """
    import argparse
    import importlib.util
    import os

    parser = argparse.ArgumentParser(description=main.__doc__)
    parser.add_argument('--run', required=True, type=Path, help='completed native run directory')
    parser.add_argument('--output', required=True, type=Path, help='explicit advisory CSV destination')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='compare exact bytes (default)')
    mode.add_argument('--write', action='store_true', help='publish the reviewed candidate')
    parser.add_argument('--expected-sha256', help='candidate digest from check; required for write')
    parser.add_argument('--workers', type=int, help='default: source run worker count')
    parser.add_argument('--baseline-profile', type=Path)
    args = parser.parse_args(argv)
    try:
        spec = importlib.util.spec_from_file_location(
            'profile_launcher', Path(__file__).with_name('test-parallel.py'))
        launcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(launcher)
        run = args.run.resolve(strict=True)
        output = Path(os.path.abspath(args.output))
        if output.resolve() != output or run == output or run in output.parents:
            raise ValueError('profile output must be ordinary and outside source run evidence')
        raw = (run / 'final.json').read_bytes()
        report = json.loads(raw)
        durations = completed_durations(report)
        census, plan = report['census'], report['plan']
        for name, expected in (
            ('request.json', {key: report[key] for key in ('mode', 'source', 'interpreter')}),
            ('census.json', census), ('plan.json', plan),
        ):
            if launcher.read_json(run / name) != expected:
                raise ValueError('profile persisted request, census or plan mismatch')
        for result in report['results']:
            if launcher.read_worker_result(run, result['key']) != result:
                raise ValueError('profile worker journal mismatch')
        children = report['children']
        expected_codes = {'discovery': 0, **{
            row['key']: 0 if row['successful'] else 1 for row in report['results']}}
        if (len(children) != len(expected_codes)
                or {row['key']: row['returncode'] for row in children} != expected_codes):
            raise ValueError('profile child process mismatch')
        data = profile_csv(durations)
        sha256 = hashlib.sha256(data).hexdigest()
        weights, audit = profile_weights(data, census)
        workers = args.workers if args.workers is not None else report['workers']
        refreshed = launcher.make_plan(census, workers, weights)
        # validate_plan proves exactly one occurrence of every original ID,
        # intact native units, original within-worker order and serial reasons.
        launcher.validate_plan(census, refreshed)
        receipt = profile_receipt(report, data, durations, raw)
        receipt_file = receipt_path(output)
        written = all(path.is_file() and path.read_bytes() == expected
                      for path, expected in ((output, data), (receipt_file, receipt)))
        proof = {
            'status': 'match' if written else 'drift',
            'sha256': sha256, 'run_sha256': hashlib.sha256(raw).hexdigest(),
            'receipt_sha256': hashlib.sha256(receipt).hexdigest(),
            'receipt_name': receipt_file.name,
            'balance': balance_verdict(refreshed, weights),
            'source': report['source'], 'population_count': len(census['ids']),
            'population_digest': census['population_digest'],
            'refreshed_population_digest': refreshed['population_digest'],
            'measured_ids': len(durations),
            'unmeasured_ids': audit['unmatched_population_ids'],
            'fallback_seconds': audit['fallback_seconds'],
            'estimates': launcher.plan_estimates(refreshed, weights),
            'recorded_plan_estimates': launcher.plan_estimates(plan, weights),
            'serial_reasons': {unit['key']: unit['serial_reason'] for unit in census['units']
                               if unit['serial_reason'] is not None},
            'load_1_5_15': list(os.getloadavg()),
        }
        if args.baseline_profile is not None:
            baseline = args.baseline_profile.read_bytes()
            old_weights, _ = profile_weights(baseline, census)
            old_plan = launcher.make_plan(census, workers, old_weights)
            proof.update(baseline_profile_sha256=hashlib.sha256(baseline).hexdigest(),
                         baseline_reproduces_recorded_plan=old_plan == plan,
                         baseline_estimates=launcher.plan_estimates(old_plan, weights))
        if args.write:
            if args.expected_sha256 != sha256:
                raise ValueError('profile write requires the exact candidate --expected-sha256 from check')
            # The receipt first: a CSV never lands without the receipt that names its bytes.
            _replace(receipt_file, receipt)
            _replace(output, data)
            proof['status'] = 'written'
        print(json.dumps(proof, ensure_ascii=False, sort_keys=True))
        return 0 if proof['status'] in ('match', 'written') else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(json.dumps({'status': 'refused', 'error': str(error)}, sort_keys=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
