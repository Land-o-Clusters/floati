"""Compare durable record validation on two Git revisions."""

import argparse
import ast
import atexit
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import lru_cache
import gzip
import hashlib
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]

if __name__ == "__main__":
    internal_mode = len(sys.argv) > 1 and sys.argv[1] in ("_capture", "_evaluate", "_detail")
    sys.path.insert(0, os.getcwd() if internal_mode else str(ROOT))

from floati.identity_fence import (
    GOVERNED_TEMP_FENCES,
    HOME_PATTERN,
    RETIRED_PRODUCT_NAME,
    redact_governed_temp_prefixes,
)
from floati.records import _SPECS, validate_record

encode = json.JSONEncoder(
    ensure_ascii=True, sort_keys=True, separators=(",", ":")
).encode


def records(value, active=None):
    """Find record objects even when a schema example wraps an entire artifact."""
    if not isinstance(value, (dict, list, tuple)):
        return
    if active is None:
        active = set()
    identity = id(value)
    if identity in active:
        return
    active.add(identity)
    if isinstance(value, dict):
        kind = value.get("kind")
        if isinstance(kind, str) and kind in _SPECS:
            yield value
        children = value.values()
    else:
        children = value
    for item in children:
        yield from records(item, active)
    active.remove(identity)


def literal(node):
    """Read pure Python literals and literal dict(...) constructors."""
    if isinstance(node, ast.Dict):
        result = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                result.update(literal(value))
            else:
                result[literal(key)] = literal(value)
        return result
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict":
        if len(node.args) > 1:
            raise ValueError("dict arguments are not literal")
        result = dict(literal(node.args[0])) if node.args else {}
        for keyword in node.keywords:
            if keyword.arg is None:
                result.update(literal(keyword.value))
            else:
                result[keyword.arg] = literal(keyword.value)
        return result
    if isinstance(node, (ast.List, ast.Tuple)):
        return [literal(item) for item in node.elts]
    if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mult)):
        left, right = literal(node.left), literal(node.right)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(left, (int, float)) and isinstance(right, (int, float)):
            return left * right
        if isinstance(left, (str, bytes, list)) and type(right) is int and 0 <= right <= 65536:
            return left * right
        raise ValueError("fixture expression is not a bounded literal")
    return ast.literal_eval(node)


def json_documents(text):
    try:
        yield json.loads(text)
    except ValueError:
        # Ledger fixtures and inline fixture strings can consist of JSON lines.
        for line in text.splitlines():
            if line.lstrip().startswith("{"):
                try:
                    yield json.loads(line)
                except ValueError:
                    continue


def source_objects(path):
    source = path.read_text(encoding="utf-8")
    if path.suffix != ".py":
        yield from json_documents(source)
        return

    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, (ast.Dict, ast.Call)):
            try:
                yield literal(node)
            except (TypeError, ValueError, OverflowError):
                continue
        elif isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bytes) and b"kind" in value:
                value = value.decode("utf-8", errors="replace")
            if isinstance(value, str) and "kind" in value:
                yield from json_documents(value)


def defaults(record):
    tenant = record.get("tenant_id")
    kind = record["kind"]
    return (tenant if isinstance(tenant, str) else "alpha"), [kind]


def fixture_text_rewriter(root):
    """Apply the public fixture vocabulary before recording the golden."""
    from floati.tenant_fence import DECLARATION_RELATIVE, load_pinned_operator_declaration
    from scripts.public_name_fence import SEAT_NAME_PATTERN, _private_coordinate_rules, seat_role_label

    private_fleet = None
    if (root / DECLARATION_RELATIVE).is_file():
        rules = _private_coordinate_rules(load_pinned_operator_declaration(root))
        private_fleet = rules["private_fleet_id"][0]

    @lru_cache(maxsize=8192)
    def rewrite(value):
        value = redact_governed_temp_prefixes(value, replacement=FIXTURE_TEMP_ROOTS.__getitem__)
        value = HOME_PATTERN.sub("/example-home/member", value)
        value = RETIRED_PRODUCT_PATTERN.sub("archive", value)
        if private_fleet is not None:
            value = private_fleet.sub("fixture-fleet", value)
        return SEAT_NAME_PATTERN.sub(
            lambda match: seat_role_label(match).replace(" ", "-"), value
        )

    return rewrite


def portable_value(value, rewrite):
    if isinstance(value, str):
        return rewrite(value)
    if isinstance(value, list):
        return [portable_value(item, rewrite) for item in value]
    if isinstance(value, dict):
        return {rewrite(key): portable_value(item, rewrite) for key, item in value.items()}
    return value


FIXTURE_TEMP_ROOTS = {
    prefix: f"/example-temp/{code}"
    for code, prefix in GOVERNED_TEMP_FENCES
}
RETIRED_PRODUCT_PATTERN = re.compile(re.escape(RETIRED_PRODUCT_NAME), re.IGNORECASE)


def capture_test_records(tests, output):
    """Enable only in disposable copies of the base suite during golden generation."""
    prefix = str(tests.resolve()) + os.sep
    schema_helper = prefix + "schema_validation.py"
    sampled_test = prefix + "test_validate_record_golden.py"
    seen = {}

    def retain(record, source, tenant=None, allowed=None):
        kind = record.get("kind")
        if not isinstance(kind, str) or kind not in _SPECS:
            return
        default_tenant, default_kinds = defaults(record)
        if tenant is None:
            tenant = default_tenant
        if allowed is None:
            allowed = default_kinds
        try:
            key = encode([record, tenant, allowed])
        except (TypeError, ValueError, OverflowError):
            return
        seen.setdefault(key, source)

    def test_frame(frame, event, value):
        if event in {"line", "return"}:
            source = "tests/" + frame.f_code.co_filename[len(prefix):]
            for local in frame.f_locals.values():
                if type(local) is dict and "kind" in local:
                    retain(local, source)
            if event == "return":
                for record in records(value):
                    retain(record, source)
        return test_frame

    def trace(frame, event, value):
        code = frame.f_code
        if code.co_filename == sampled_test:
            return None
        if code.co_filename == schema_helper:
            # The public helper receives the complete example. Its recursive
            # schema traversal rereads that input and produces no test records.
            if code.co_name == "validate_json_schema":
                for record in records(frame.f_locals["instance"]):
                    retain(record, "tests/schema_validation.py")
            return None
        if code.co_filename.startswith(prefix):
            if code.co_name in {"<genexpr>", "<listcomp>", "<dictcomp>", "<setcomp>"}:
                frame.f_trace_lines = False
            return test_frame
        caller = frame.f_back
        if not caller or not caller.f_code.co_filename.startswith(prefix):
            return None
        if code.co_name == "validate_record" and code.co_filename.endswith("/floati/records.py"):
            arguments = frame.f_locals
            record = arguments["record"]
            allowed = arguments["allowed_kinds"]
            if (
                isinstance(record, dict)
                and isinstance(allowed, (set, frozenset))
                and all(isinstance(kind, str) for kind in allowed)
            ):
                source = "tests/" + caller.f_code.co_filename[len(prefix):]
                retain(record, source, arguments["expected_tenant"], sorted(allowed))
        return None

    @atexit.register
    def write_capture():
        if seen:
            with (output / f"{os.getpid()}.jsonl").open("w", encoding="ascii") as stream:
                for value, source in sorted(seen.items()):
                    stream.write(value[:-1] + "," + encode(source) + "]\n")

    threading.settrace(trace)
    sys.settrace(trace)


def collect(root, captures):
    seeds = {}
    rewrite = fixture_text_rewriter(root)

    def add(record, tenant, allowed, source):
        kind = record.get("kind")
        if not isinstance(kind, str) or kind not in _SPECS:
            return
        try:
            key = encode([record, tenant, allowed])
            key = encode(portable_value(json.loads(key), rewrite))
        except (TypeError, ValueError, OverflowError):
            return
        seeds.setdefault(key, source)

    paths = itertools.chain(
        (root / "schemas").rglob("*.schema.json"),
        (root / "tests").rglob("*.py"),
        (root / "tests").rglob("*.json"),
        (root / "tests").rglob("*.jsonl"),
        (root / "tests").rglob("*.ndjson"),
        (root / "tests/fixtures").rglob("*.txt"),
    )
    for path in sorted(paths):
        if path.name == "test_validate_record_golden.py":
            continue
        for value in source_objects(path):
            for record in records(value):
                add(record, *defaults(record), path.relative_to(root).as_posix())

    for path in sorted(captures):
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                record, tenant, allowed, source = json.loads(line)
                for item in records(record):
                    if item is record:
                        add(item, tenant, allowed, source)
                    else:
                        add(item, *defaults(item), source)

    for key, source in sorted(seeds.items()):
        yield (*json.loads(key), source)


NO_OUT_OF_RANGE_VALUE = object()


def out_of_range(value):
    if isinstance(value, str):
        return "\x00"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return 2**64
    if isinstance(value, dict):
        return dict(value, characterization_unknown=True)
    if isinstance(value, list):
        if not value:
            return [None]
        # Retain the element type so the mutation exercises the record rule,
        # without depending on the comparison order of a mixed-type set.
        outside = out_of_range(value[0])
        return [*value, value[0] if outside is NO_OUT_OF_RANGE_VALUE else outside]
    return NO_OUT_OF_RANGE_VALUE


def mutations(record):
    yield "original", record
    unknown = "characterization_unknown"
    while unknown in record:
        unknown += "_"
    yield f"unknown key {unknown}", dict(record, **{unknown: True})
    for field, value in sorted(record.items()):
        dropped = record.copy()
        del dropped[field]
        yield f"drop {field}", dropped
        yield f"wrong type {field}", dict(record, **{field: {} if not isinstance(value, dict) else []})
        empty = {str: "", list: [], dict: {}, int: 0, float: 0.0, bool: False}.get(type(value))
        if encode(empty) != encode(value):
            yield f"empty {field}", dict(record, **{field: empty})
        outside = out_of_range(value)
        if outside is not NO_OUT_OF_RANGE_VALUE:
            yield f"out of range {field}", dict(record, **{field: outside})


def outcome(candidate, tenant, allowed, integrity):
    try:
        normalized = validate_record(candidate, tenant, allowed, integrity=integrity)
    except Exception as exc:
        # Malformed legacy inputs can also raise native exceptions.
        error = type(exc)
        return ["refused", f"{error.__module__}.{error.__qualname__}", str(exc)]
    return ["accepted", normalized]


def outcomes(record, tenant, kinds):
    allowed = frozenset(kinds)
    for mutation, candidate in mutations(record):
        for integrity in (False, True):
            yield [mutation, integrity, outcome(candidate, tenant, allowed, integrity)]


def signature(kind, case):
    mutation, integrity, result = case
    if result[0] == "refused":
        return (kind, *result[1:])
    if mutation == "original":
        return (kind, "accepted", integrity)
    return None


class Sample:
    """Keep the shortest deterministic witness per kind and exact refusal."""

    def __init__(self):
        self.witnesses = {}

    def offer(self, seed_text, kind, case):
        key = signature(kind, case)
        if key is None:
            return
        mutation, integrity, _ = case
        rank = (len(seed_text), seed_text, mutation, integrity)
        current = self.witnesses.get(key)
        if current is None or rank < current[0]:
            self.witnesses[key] = (rank, case)

    def rows(self):
        by_seed = defaultdict(list)
        for rank, case in self.witnesses.values():
            by_seed[rank[1]].append(case)
        for seed, cases in sorted(by_seed.items()):
            yield (*json.loads(seed), sorted(cases, key=lambda case: case[:2]))

    def write(self, path):
        rows = list(self.rows())
        kinds = sorted({row[0]["kind"] for row in rows})
        signatures = {key[1:] for key in self.witnesses if key[1] != "accepted"}
        header = {"kinds": kinds, "exact_refusals": len(signatures),
                  "kind_refusals": sum(key[1] != "accepted" for key in self.witnesses)}
        with path.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as golden:
            for row in itertools.chain([header], rows):
                golden.write((encode(row) + "\n").encode("ascii"))
        return {**header, "seeds": len(rows), "cases": sum(len(row[-1]) for row in rows)}


def read_rows(path):
    opener = gzip.open if path.suffix == ".gz" else open
    with opener(path, "rt", encoding="ascii") as stream:
        for line in stream:
            yield json.loads(line)


def record_corpus(output):
    tests = Path.cwd() / "tests"
    capture_test_records(tests, output)
    loader = unittest.TestLoader()
    suite = loader.discover(str(tests), top_level_dir=str(tests.parent))
    if loader.errors:
        raise SystemExit("cannot discover record fixtures:\n" + "\n".join(loader.errors))
    count = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not count or result.testsRun != count:
        raise SystemExit(f"incomplete record capture: {result.testsRun}/{count} tests started")
    print(f"record capture ran {count} tests with {len(result.failures)} failures and "
          f"{len(result.errors)} errors")


def evaluate_shard(input_path, output_path, sample_path=None):
    sample = Sample() if sample_path else None
    with output_path.open("w", encoding="ascii") as receipts:
        for position, seed in read_rows(input_path):
            record, tenant, kinds, _ = seed
            digest = hashlib.sha256()
            count = 0
            seed_text = encode(seed) if sample is not None else None
            for case in outcomes(record, tenant, kinds):
                digest.update((encode(case) + "\n").encode("ascii"))
                count += 1
                if sample is not None:
                    sample.offer(seed_text, record["kind"], case)
            receipts.write(encode([position, count, digest.hexdigest()]) + "\n")
    if sample is not None:
        sample.write(sample_path)


def replay_detail(input_path):
    for seed in read_rows(input_path):
        record, tenant, kinds, _ = seed
        for case in outcomes(record, tenant, kinds):
            print(encode(case))


def git(*args):
    return subprocess.check_output(["git", "-C", ROOT, *args], text=True).strip()


def checkout(stack, scratch, label, ref):
    revision = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    tree = scratch / label
    git("worktree", "add", "--detach", "--quiet", tree, revision)
    stack.callback(git, "worktree", "remove", "--force", tree)
    return tree, revision


def run_worker(tree, scratch, mode, *paths, hash_seed=1, **options):
    with tempfile.TemporaryDirectory(dir=scratch, prefix="worker-") as home:
        return subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), mode, *map(str, paths)],
            cwd=tree,
            env={**os.environ, "HOME": home, "TMPDIR": home, "PYTHONDONTWRITEBYTECODE": "1",
                 "PYTHONHASHSEED": str(hash_seed)},
            check=True, **options,
        )


def shard_seeds(seeds, scratch, workers):
    paths = [scratch / f"inputs-{index}.jsonl" for index in range(workers)]
    counts = Counter()
    with ExitStack() as stack:
        streams = [stack.enter_context(path.open("w", encoding="ascii")) for path in paths]
        for position, seed in enumerate(seeds):
            record, tenant, kinds, source = seed
            if not isinstance(record.get("kind"), str):
                raise ValueError("corpus seed must name a record kind")
            counts[record["kind"]] += 1
            streams[position % workers].write(encode([position, seed]) + "\n")
    if not counts:
        raise ValueError("the differential corpus is empty")
    return paths, counts


def evaluate(tree, scratch, shards, label, hash_seed, sample):
    outputs = [scratch / f"{label}-{index}.jsonl" for index in range(len(shards))]
    samples = [scratch / f"{label}-sample-{index}.gz" for index in range(len(shards))] if sample else []
    with ThreadPoolExecutor(max_workers=len(shards)) as executor:
        tasks = []
        for index, (shard, output) in enumerate(zip(shards, outputs)):
            paths = (shard, output, samples[index]) if sample else (shard, output)
            tasks.append(executor.submit(run_worker, tree, scratch, "_evaluate", *paths,
                                         hash_seed=hash_seed))
        for task in tasks:
            task.result()
    return outputs, samples


def compare(shards, left, right, base, tip, scratch, hash_seed):
    total = 0
    for shard, base_receipt, tip_receipt in zip(shards, left, right):
        receipts = itertools.zip_longest(read_rows(base_receipt), read_rows(tip_receipt))
        for expected, observed in receipts:
            if expected is None or observed is None or expected[0] != observed[0]:
                raise ValueError("validator receipt row mismatch")
            if expected != observed:
                seed = next(seed for position, seed in read_rows(shard) if position == expected[0])
                detail = scratch / "first-mismatch.jsonl"
                detail.write_text(encode(seed) + "\n", encoding="ascii")
                baseline, candidate = [
                    run_worker(tree, scratch, "_detail", detail, hash_seed=hash_seed,
                               capture_output=True, text=True).stdout.splitlines()
                    for tree in (base, tip)
                ]
                for before, after in itertools.zip_longest(baseline, candidate):
                    if before != after:
                        raise ValueError(f"{seed[0]['kind']} | seed {expected[0]} ({seed[3]}) | "
                                         f"expected {before}, got {after}")
                raise ValueError("validator receipt digest mismatch")
            total += expected[1]
    return total


def merge_sample(paths, destination):
    selection = Sample()
    for path in paths:
        rows = read_rows(path)
        next(rows)
        for record, tenant, kinds, source, cases in rows:
            seed = encode([record, tenant, kinds, source])
            for case in cases:
                selection.offer(seed, record["kind"], case)
    summary = selection.write(destination)
    print(encode({**summary, "kinds": len(summary["kinds"])}))


def differential(args):
    if not 1 <= args.workers <= 6:
        raise ValueError("workers must be from 1 to 6")
    with tempfile.TemporaryDirectory(prefix="durable-records-") as name, ExitStack() as stack:
        scratch = Path(name)
        base, base_revision = checkout(stack, scratch, "base", args.base)
        tip, tip_revision = checkout(stack, scratch, "tip", args.tip)
        print(f"base={base_revision} tip={tip_revision} hash_seed={args.hash_seed}", flush=True)
        if args.seed_file:
            seeds = read_rows(args.seed_file)
        else:
            capture = scratch / "captures"
            capture.mkdir()
            print("Recording base-suite inputs", flush=True)
            log = capture / "suite.log"
            try:
                with log.open("w", encoding="utf-8") as transcript:
                    run_worker(base, scratch, "_capture", capture, hash_seed=args.hash_seed,
                               stdout=transcript, stderr=subprocess.STDOUT)
            except subprocess.CalledProcessError as exc:
                raise SystemExit(log.read_text(encoding="utf-8")[-8000:]) from exc
            print(log.read_text(encoding="utf-8").splitlines()[-1], flush=True)
            seeds = collect(base, capture.glob("*.jsonl"))
        shards, counts = shard_seeds(seeds, scratch, args.workers)
        print(encode({"seeds": sum(counts.values()), "kinds": len(counts)}), flush=True)
        left, samples = evaluate(base, scratch, shards, "base", args.hash_seed, args.sample_to)
        right, _ = evaluate(tip, scratch, shards, "tip", args.hash_seed, False)
        total = compare(shards, left, right, base, tip, scratch, args.hash_seed)
        if args.sample_to:
            merge_sample(samples, args.sample_to)
        print(encode({"matched_outcomes": total, "per_kind_seeds": dict(counts)}))


def main():
    internal = {"_capture": record_corpus, "_evaluate": evaluate_shard, "_detail": replay_detail}
    if len(sys.argv) > 1 and sys.argv[1] in internal:
        internal[sys.argv[1]](*map(Path, sys.argv[2:]))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--tip", required=True)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--hash-seed", type=int, default=1)
    parser.add_argument("--seed-file", type=Path, help="optional saved input-only JSONL corpus")
    parser.add_argument("--sample-to", type=Path, help="write a sampled golden from base outcomes")
    differential(parser.parse_args())


if __name__ == "__main__":
    main()
