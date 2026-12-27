#!/usr/bin/env python3
"""Static review list: prior owners of every new or changed test binding.

Source only. No test module is imported, discovered by unittest or executed.
The tool mirrors `unittest.TestLoader.discover(".", top_level_dir=".")` over
the tree's AST, resolves each executed ID to the def that runs and to the
fixture it reaches (lifecycle hooks, self/super helpers, module helpers), and
compares those against the base tree and against every other execution.

Each owner gets a verdict. duplicate-candidate: the same def or an equivalent
body runs under the same effective fixture. distinct: a named difference
(class setup, teardown, helper, test-name dispatch, exact-ID reader).
unresolved: static reading cannot decide. Nothing is deleted or skipped; a
reviewer disposes of every hit. Exact binding collisions (the rules of
tests/test_test_hygiene.py, and duplicate execution IDs the native runner
refuses) are listed separately and are the only result that exits 1.

status "review-required" means the population or a resolution is incomplete
(unreadable module, unknown load_tests, unknown base, stale cache entry, or a
static census that disagrees with a supplied native population). A partial
population is never reported clean.
"""

import argparse
import ast
import builtins
import collections
import csv
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath

VERSION = "test-duplicate-report.v1"
VALID_MODULE = re.compile(r"[_a-z]\w*\.py$", re.IGNORECASE)
TESTCASE_ROOTS = {"unittest.TestCase", "unittest.case.TestCase", "unittest.IsolatedAsyncioTestCase",
                  "unittest.async_case.IsolatedAsyncioTestCase"}
HOOKS = ("setUp", "tearDown", "setUpClass", "tearDownClass", "asyncSetUp", "asyncTearDown", "run",
         "__init__", "debug", "doCleanups", "_callSetUp", "_callTestMethod", "_callTearDown")
NOT_CALLABLE_DECORATORS = {"property", "cached_property", "functools.cached_property"}
READER_SUFFIXES = (".py", ".json", ".csv", ".sh", ".yml", ".yaml", ".toml", ".cfg", ".txt")
ID_TOKEN = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\.(?:test\w*|runTest)\b")
POPULATION_RECORD = 200


class Unresolved(Exception):
    pass


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = dotted(node.value)
        return inner and inner + "." + node.attr
    return None


def strip_doc(body):
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
        return body[1:]
    return body


def repeated(elements):
    dumps = collections.Counter(ast.dump(element) for element in elements)
    seen, result = set(), []
    for element in elements:
        key = ast.dump(element)
        if dumps[key] > 1 and key not in seen:
            seen.add(key)
            result.append(ast.unparse(element))
    return result


class _Rename(ast.NodeTransformer):
    def __init__(self, names):
        self.names = names

    def visit_Name(self, node):
        return ast.Name(id=self.names.get(node.id, node.id), ctx=node.ctx)

    def visit_arg(self, node):
        node.arg = self.names.get(node.arg, node.arg)
        return node


def _self_name(node):
    return isinstance(node, ast.Name) and node.id in ("self", "cls")


def function_summary(fn, deep=True):
    decorators = [dotted(d) or "<expr>" for d in fn.decorator_list]
    if not deep:  # outside the test scopes only names, kinds and decorators matter
        return {"kind": "def", "line": fn.lineno, "content": None, "decorators": decorators,
                "refs": {"self": [], "super": [], "name": []}, "flags": [], "loops": [], "iterated": [],
                "assigns": {}, "transparent": None}
    body = strip_doc(fn.body)
    nodes = [inner for statement in body for inner in ast.walk(statement)]
    names = [arg.arg for arg in ast.walk(fn.args) if isinstance(arg, ast.arg)]
    for node in nodes:
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            names.append(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
    local = {}
    for name in names:
        local.setdefault(name, "_v%d" % len(local))
    refs = {"self": set(), "super": set(), "name": set()}
    flags, loops, iterated = set(), [], set()
    for node in nodes:
        if isinstance(node, ast.Attribute) and _self_name(node.value):
            refs["self"].add(node.attr)
            if node.attr in ("_testMethodName", "id", "shortDescription"):
                flags.add("name_dispatch")
            if node.attr == "__class__":
                flags.add("class_dispatch")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and\
                isinstance(node.func.value, ast.Call) and dotted(node.func.value.func) == "super":
            refs["super"].add(node.func.attr)
        elif isinstance(node, ast.Call) and dotted(node.func) in ("getattr", "setattr", "hasattr") and\
                node.args and _self_name(node.args[0]):
            key = node.args[1] if len(node.args) > 1 else None
            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                refs["self"].add(key.value)
            else:
                flags.add("dynamic_attribute")
        elif isinstance(node, ast.Call) and dotted(node.func) == "type" and node.args and _self_name(node.args[0]):
            flags.add("class_dispatch")
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in local:
            refs["name"].add(node.id)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            if isinstance(node.iter, (ast.List, ast.Tuple, ast.Set)) and repeated(node.iter.elts):
                loops.append({"line": node.iter.lineno, "repeated": repeated(node.iter.elts)})
            elif isinstance(node.iter, ast.Name):
                iterated.add(node.iter.id)
            elif isinstance(node.iter, ast.Attribute) and _self_name(node.iter.value):
                iterated.add("self." + node.iter.attr)
    assigns, transparent = {}, None
    for statement in body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and\
                isinstance(statement.targets[0], ast.Attribute) and _self_name(statement.targets[0].value):
            assigns[statement.targets[0].attr] = digest(ast.dump(statement.value))
    first = body[0] if body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Call) and\
            isinstance(first.value.func, ast.Attribute) and first.value.func.attr == fn.name and\
            isinstance(first.value.func.value, ast.Call) and dotted(first.value.func.value.func) == "super" and\
            all(isinstance(s, ast.Assign) and len(s.targets) == 1 and isinstance(s.targets[0], ast.Attribute)
                and _self_name(s.targets[0].value) for s in body[1:]):
        transparent = assigns
    # Rename locals last and in place: the module AST is discarded after summarising.
    normal = _Rename(local).visit(ast.Module(body=body, type_ignores=[]))
    content = digest(ast.dump(normal) + "|".join(ast.dump(d) for d in fn.decorator_list) + type(fn).__name__)
    return {"kind": "def", "line": fn.lineno, "content": content, "decorators": decorators,
            "refs": {key: sorted(value) for key, value in refs.items()}, "flags": sorted(flags),
            "loops": loops, "iterated": sorted(iterated), "assigns": assigns, "transparent": transparent}


def assign_summary(value, line):
    content = digest(ast.dump(value))
    if isinstance(value, ast.Lambda):
        kind = "callable"
    elif dotted(value):
        return {"kind": "assign", "line": line, "content": content, "ref": dotted(value)}
    elif isinstance(value, ast.Call):
        kind = "callable"
    else:
        kind = "data"
    result = {"kind": "assign", "line": line, "content": content, "value": kind}
    if isinstance(value, (ast.List, ast.Tuple, ast.Set)) and repeated(value.elts):
        result["repeated"] = repeated(value.elts)
    return result


class _Eval:
    """Evaluate the few path and name expressions draft discovery adapters use."""

    def __init__(self, path, assigns, functions):
        self.path, self.assigns, self.functions = path, assigns, functions

    def value(self, node, env):
        if isinstance(node, ast.Constant) and isinstance(node.value, (str, int)):
            return node.value
        if isinstance(node, ast.Name):
            if node.id == "__file__":
                return self.path
            if node.id in env:
                return env[node.id]
            if node.id in self.assigns:
                return self.value(self.assigns[node.id], {})
        if isinstance(node, ast.Call) and dotted(node.func) in ("Path", "pathlib.Path") and len(node.args) == 1:
            return PurePosixPath(self.value(node.args[0], env))
        if isinstance(node, ast.Call) and dotted(node.func) == "str" and len(node.args) == 1:
            return str(self.value(node.args[0], env))
        if isinstance(node, ast.Attribute) and node.attr == "parent":
            return self.value(node.value, env).parent
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute) and node.value.attr == "parents":
            index = node.slice.value if isinstance(node.slice, getattr(ast, "Index", ())) else node.slice
            return self.value(node.value.value, env).parents[self.value(index, env)]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self.value(node.left, env) / self.value(node.right, env)
        if isinstance(node, (ast.Tuple, ast.List)):
            return tuple(self.value(element, env) for element in node.elts)
        if isinstance(node, ast.JoinedStr):
            return "".join(str(self.value(part.value, env)) if isinstance(part, ast.FormattedValue)
                           else part.value for part in node.values)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in self.functions:
            return self.load(self.functions[node.func.id], [self.value(arg, env) for arg in node.args])
        if isinstance(node, ast.Call) and dotted(node.func) == "tuple" and len(node.args) == 1 and\
                isinstance(node.args[0], ast.GeneratorExp) and len(node.args[0].generators) == 1:
            generator = node.args[0].generators[0]
            if dotted(generator.iter.func) == "enumerate" and isinstance(generator.target, ast.Tuple):
                names = [element.id for element in generator.target.elts]
                return tuple(self.value(node.args[0].elt, {**env, names[0]: index, names[1]: item})
                             for index, item in enumerate(self.value(generator.iter.args[0], env)))
        raise Unresolved("unevaluated expression at line %s" % getattr(node, "lineno", "?"))

    def load(self, fn, args):
        env = {arg.arg: value for arg, value in zip(fn.args.args, args)}
        spec = root = None
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and (dotted(node.func) or "").endswith("spec_from_file_location"):
                spec = node
            if isinstance(node, ast.Call) and dotted(node.func) == "sys.path.insert" and len(node.args) == 2:
                root = self.value(node.args[1], env)
        if spec is None:
            raise Unresolved("loader function without spec_from_file_location")
        path = os.path.normpath(str(self.value(spec.args[1], env)))
        root = os.path.normpath(str(root)) if root is not None else None
        if path.startswith(".."):
            raise Unresolved("dynamic module outside the tree")
        return {"dynamic": self.value(spec.args[0], env), "path": path, "root": root}


def _load_tests_ops(fn, functions, depth=0):
    ops = []
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        attribute = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if attribute in ("loadTestsFromName", "loadTestsFromNames", "discover"):
            raise Unresolved("load_tests uses " + attribute)
        if attribute == "loadTestsFromTestCase" and node.args and isinstance(node.args[0], ast.Name):
            ops.append(["case", node.args[0].id])
        elif attribute == "loadTestsFromModule" and node.args and isinstance(node.args[0], ast.Name):
            source = node.args[0].id
            for outer in ast.walk(fn):
                for generator in getattr(outer, "generators", ()):
                    if dotted(generator.target) == source and isinstance(generator.iter, ast.Name):
                        source = generator.iter.id
            ops.append(["modules", source])
        elif isinstance(node.func, ast.Name) and len(node.args) == 1 and isinstance(node.args[0], ast.Constant)\
                and isinstance(node.args[0].value, str):
            ops.append(["method", node.func.id, node.args[0].value])
        elif isinstance(node.func, ast.Name) and node.func.id in functions and depth < 3 and\
                functions[node.func.id] is not fn:
            ops.extend(_load_tests_ops(functions[node.func.id], functions, depth + 1))
    if not ops and depth == 0:
        raise Unresolved("load_tests builds no recognised suite")
    return ops


def summarize(path, data, deep=True):
    """Per-file summary: everything the analysis reads, JSON-serialisable and cacheable."""
    try:
        tree = ast.parse(data, filename=path)
    except (SyntaxError, ValueError) as error:
        return {"error": "unparseable: %s" % error}
    summary = {"order": [], "classes": {}, "functions": {}, "assigns": {}, "load_tests": None, "dynamic": {}}
    functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assign_nodes = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets
                    if isinstance(t, ast.Name)}
    _interpret_adapters(path, summary, functions, assign_nodes)  # before summaries rename locals in place
    _hygiene_collisions(tree, summary)

    def visit(statements, conditional):
        for node in statements:
            if isinstance(node, ast.ClassDef):
                members = {}
                for statement in node.body:
                    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        members[statement.name] = function_summary(statement, deep)
                    elif isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                        for target in getattr(statement, "targets", [getattr(statement, "target", None)]):
                            if isinstance(target, ast.Name):
                                members[target.id] = assign_summary(statement.value, statement.lineno)
                    elif isinstance(statement, ast.ClassDef):
                        members[statement.name] = {"kind": "class", "line": statement.lineno,
                                                   "content": digest(ast.dump(statement)) if deep else None}
                bases = [dotted(b) or "<expr>" for b in node.bases]
                content = digest(json.dumps([bases, sorted((k, v["content"]) for k, v in members.items()
                                                           if v["content"])]))
                summary["classes"][node.name] = {"line": node.lineno, "members": members, "bases": bases,
                                                 "content": content, "conditional": conditional}
                summary["order"].append(["class", node.name])
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                summary["functions"][node.name] = function_summary(node, deep)
                summary["order"].append(["def", node.name])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    summary["order"].append(["import", alias.name, alias.asname])
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    summary["order"].append(["from", node.module or "", node.level, alias.name, alias.asname])
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                for target in getattr(node, "targets", [getattr(node, "target", None)]):
                    if isinstance(target, ast.Name):
                        summary["assigns"][target.id] = assign_summary(node.value, node.lineno)
                        summary["order"].append(["assign", target.id])
            elif isinstance(node, ast.Delete):
                summary["order"].extend(["del", target.id] for target in node.targets if isinstance(target, ast.Name))
            elif isinstance(node, (ast.If, ast.Try, ast.With)):
                # An except handler is the failed-import path; the measured population ran the body.
                for field in ("body", "orelse", "finalbody"):
                    visit(getattr(node, field, []), True)

    visit(tree.body, False)
    return summary


def _interpret_adapters(path, summary, functions, assign_nodes):
    """Statically read draft discovery adapters and load_tests selections."""
    evaluator = _Eval(PurePosixPath(path), assign_nodes, functions)
    for name, value in assign_nodes.items():
        call = value.args[0].elt if isinstance(value, ast.Call) and dotted(value.func) == "tuple" and\
            value.args and isinstance(value.args[0], ast.GeneratorExp) else value
        loader = functions.get(dotted(call.func)) if isinstance(call, ast.Call) else None
        if loader is not None and any("spec_from_file_location" in (dotted(n.func) or "")
                                      for n in ast.walk(loader) if isinstance(n, ast.Call)):
            try:
                loaded = evaluator.value(value, {})
                summary["dynamic"][name] = list(loaded) if isinstance(loaded, tuple) else [loaded]
            except (Unresolved, TypeError, IndexError, KeyError, AttributeError) as error:
                summary["dynamic"][name] = {"unresolved": str(error)}
    if "load_tests" in functions:
        try:
            summary["load_tests"] = {"ops": _load_tests_ops(functions["load_tests"], functions)}
        except Unresolved as error:
            summary["load_tests"] = {"unresolved": str(error)}


def _hygiene_collisions(tree, summary):
    """The tests/test_test_hygiene.py binding rules, over this file."""
    shadows, by_name = [], collections.defaultdict(list)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            names = collections.Counter(s.name for s in node.body if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                                        and s.name.startswith("test_"))
            shadows += [["class_shadow", "%s::%s" % (node.name, name), seen] for name, seen in sorted(names.items()) if seen > 1]
    for node in tree.body:
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        for statement in members:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name.startswith("test_"):
                by_name[statement.name].append(statement.lineno)
    shadows += [["file_scoped_name", name, sorted(lines)] for name, lines in sorted(by_name.items()) if len(lines) > 1]
    classes = collections.Counter(node.name for node in tree.body if isinstance(node, ast.ClassDef))
    shadows += [["class_name", name, seen] for name, seen in sorted(classes.items()) if seen > 1]
    summary["collisions"] = shadows


class Tree:
    """A source tree read from a Git commit or a directory, with a per-blob summary cache."""

    def __init__(self, repo, ref=None, directory=None, cache=None):
        self.cache, self.stale, self._data, self._summaries = cache, [], {}, {}
        if directory is not None:
            self.root, self.label = Path(directory), "worktree"
            self.blobs = {}
            for base, dirs, files in os.walk(self.root):
                dirs[:] = sorted(d for d in dirs if d != ".git")
                for name in files:
                    relative = os.path.relpath(os.path.join(base, name), self.root).replace(os.sep, "/")
                    self.blobs[relative] = None
        else:
            self.root = None
            self.repo = repo
            self.label = _git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").strip()
            listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", self.label)
            self.blobs = {}
            for entry in filter(None, listing.split("\0")):
                meta, path = entry.split("\t", 1)
                mode, kind, sha = meta.split()
                if kind == "blob" and mode != "120000":
                    self.blobs[path] = sha

    def read(self, path):
        if path not in self._data:
            if self.root is not None:
                data = (self.root / path).read_bytes()
                self.blobs[path] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
                self._data[path] = data
            else:
                wanted = [path] + [p for p in self.blobs if p != path and p not in self._data and
                                   p.endswith(READER_SUFFIXES) and not p.startswith("docs/")]
                self._data.update(zip(wanted, _cat(self.repo, [self.blobs[p] for p in wanted])))
        return self._data[path]

    def exists(self, path):
        return path in self.blobs

    def summary(self, path, deep=True):
        if (path, deep) in self._summaries:
            return self._summaries[(path, deep)]
        data = self.read(path)
        key = digest("%s|%s|%s|%s|%s" % (VERSION, sys.version_info[:2], path, self.blobs[path], deep))
        entry = Path(self.cache) / (key + ".json") if self.cache else None
        result = None
        if entry is not None and entry.exists():
            try:
                cached = json.loads(entry.read_text())
                if cached["key"] != key or cached["digest"] != digest(json.dumps(cached["summary"], sort_keys=True)):
                    raise ValueError("key or digest mismatch")
                result = cached["summary"]
            except (ValueError, KeyError, TypeError):
                self.stale.append(path)
                result = {"error": "stale index entry %s" % entry.name}
        if result is None:
            result = summarize(path, data.decode("utf-8", "replace"), deep)
            if entry is not None:
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_text(json.dumps({"key": key, "summary": result, "digest":
                                             digest(json.dumps(result, sort_keys=True))}, sort_keys=True))
        self._summaries[(path, deep)] = result
        return result


def _git(repo, *args):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode:
        raise ValueError("git input unavailable: " + " ".join(args))
    return result.stdout


def _cat(repo, shas):
    output = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], input=("\n".join(shas) + "\n").encode(),
                            capture_output=True, check=True).stdout
    position = 0
    for _ in shas:
        header_end = output.index(b"\n", position)
        size = int(output[position:header_end].split()[2])
        yield output[header_end + 1:header_end + 1 + size]
        position = header_end + 2 + size


class Analysis:
    """Executions of one tree, each with its effective fixture."""

    def __init__(self, tree):
        self.tree, self.unresolved, self._ns, self._contexts, self._mro = tree, [], {}, {}, {}
        self.executions, self.collisions = [], []
        self.scopes = set()
        self._discover()
        ids = collections.Counter(execution["id"] for execution in self.executions)
        self.collisions += [{"rule": "execution_id", "where": test_id, "detail": count}
                            for test_id, count in sorted(ids.items()) if count > 1]
        self.by_id = {execution["id"]: execution for execution in self.executions}

    # Modules and names -------------------------------------------------------------
    def summary(self, path):
        """Full summaries inside the test scopes; names and kinds only for product modules."""
        return self.tree.summary(path, deep=self.in_scope(path))

    def module_path(self, name, roots=()):
        parts = name.split(".")
        for root in ("",) + tuple(r + "/" for r in roots if r):
            for candidate in (root + "/".join(parts) + ".py", root + "/".join(parts) + "/__init__.py"):
                if self.tree.exists(candidate):
                    return candidate
        return None

    def namespace(self, module):
        name, path, roots = module
        if module in self._ns:
            return self._ns[module]
        self._ns[module] = namespace = {}
        summary = self.summary(path)
        if "error" in summary:
            raise Unresolved("%s %s" % (path, summary["error"]))
        package = name.split(".") if path.endswith("__init__.py") else name.split(".")[:-1]
        for item in summary["order"]:
            kind = item[0]
            if kind == "class":
                namespace[item[1]] = ("class", module, item[1])
            elif kind == "def":
                namespace[item[1]] = ("function", module, item[1])
            elif kind == "import":
                target = item[1] if item[2] else item[1].split(".")[0]
                namespace[item[2] or target] = self._module_binding(target, roots)
            elif kind == "from":
                base = item[1]
                if item[2]:
                    base = ".".join(package[:len(package) - item[2] + 1] + ([item[1]] if item[1] else []))
                if item[3] == "*":
                    if self.module_path(base, roots):
                        source = self.namespace((base, self.module_path(base, roots), roots))
                        namespace.update((k, v) for k, v in source.items() if not k.startswith("_"))
                    continue
                namespace[item[4] or item[3]] = self._member(base, item[3], roots)
            elif kind == "assign":
                assigned = summary["assigns"][item[1]]
                if item[1] in summary["dynamic"]:
                    namespace[item[1]] = ("dynamic", summary["dynamic"][item[1]])
                elif "ref" in assigned:
                    namespace[item[1]] = self.resolve(module, assigned["ref"])
                else:
                    namespace[item[1]] = ("data", module, item[1])
            elif kind == "del":
                namespace.pop(item[1], None)
        return namespace

    def _module_binding(self, name, roots):
        path = self.module_path(name, roots)
        return ("module", (name, path, roots)) if path else ("external", name)

    def _member(self, base, attribute, roots):
        if self.module_path(base + "." + attribute, roots):
            return self._module_binding(base + "." + attribute, roots)
        path = self.module_path(base, roots)
        if path is None:
            return ("external", base + "." + attribute)
        return self.namespace((base, path, roots)).get(attribute, ("unknown", base + "." + attribute))

    def resolve(self, module, expression):
        head, *rest = expression.split(".")
        binding = self.namespace(module).get(head)
        if binding is None:
            return ("external", expression) if hasattr(builtins, head) else ("unknown", expression)
        for part in rest:
            if binding[0] == "module":
                binding = self._member(binding[1][0], part, binding[1][2])
            elif binding[0] == "external":
                binding = ("external", binding[1] + "." + part)
            else:
                return ("unknown", expression)
        return binding

    # Classes ------------------------------------------------------------------------
    def klass(self, ref):
        return self.summary(ref[0][1])["classes"][ref[1]]

    def bases(self, ref):
        result = []
        for base in self.klass(ref)["bases"]:
            binding = self.resolve(ref[0], base) if base != "<expr>" else ("unknown", base)
            if binding[0] == "class":
                result.append((binding[1], binding[2]))
            elif binding[0] == "external" and binding[1] in TESTCASE_ROOTS:
                result.append(("<root>", "TestCase"))
            elif binding[0] == "external" and not re.search(r"test", binding[1], re.IGNORECASE):
                result.append(("<opaque>", binding[1]))  # a non-test library class binds no test methods
            else:
                result.append(("<unknown>", base))
        return result

    def mro(self, ref, seen=()):
        if ref[0] in ("<root>", "<opaque>", "<unknown>"):
            return [ref]
        if ref in self._mro:
            return self._mro[ref]
        if ref in seen:
            raise Unresolved("cyclic bases at %s" % (ref,))
        bases = self.bases(ref)
        sequences = [s for s in [list(self.mro(base, seen + (ref,))) for base in bases] + [bases] if s]
        result = [ref]
        while sequences:
            head = next((s[0] for s in sequences if not any(s[0] in other[1:] for other in sequences)), None)
            if head is None:
                raise Unresolved("inconsistent MRO at %s" % (ref,))
            result.append(head)
            sequences = [r for r in ([i for i in s if i != head] for s in sequences) if r]
        self._mro[ref] = result
        return result

    def lookup(self, cls, name, after=None):
        chain = self.mro(cls)
        if after is not None:
            chain = chain[chain.index(after) + 1:] if after in chain else []
        for ref in chain:
            if ref[0] in ("<root>", "<opaque>", "<unknown>"):
                continue
            member = self.klass(ref)["members"].get(name)
            if member is not None:
                return ref, member
        return None

    def effective(self, cls, name, after=None):
        """Resolve `name`, skipping an override that only calls super and re-assigns equal values."""
        found = self.lookup(cls, name, after)
        while found and found[1].get("transparent") is not None:
            following = self.lookup(cls, name, found[0])
            if not following or following[1].get("kind") != "def" or any(
                    following[1]["assigns"].get(k) != v for k, v in found[1]["transparent"].items()):
                break
            found = following
        return found

    def callable_member(self, ref, member):
        if member["kind"] == "def":
            return not set(member["decorators"]) & NOT_CALLABLE_DECORATORS
        if member["kind"] == "class" or member.get("value") == "callable":
            return True
        if "ref" in member:
            target = self.klass(ref)["members"].get(member["ref"])
            if target is not None and target is not member:
                return self.callable_member(ref, target)
            return self.resolve(ref[0], member["ref"])[0] in ("function", "class", "external", "unknown")
        return False

    def test_names(self, ref):
        chain = self.mro(ref)
        if any(r[0] == "<unknown>" for r in chain):
            raise Unresolved("unknown base under %s.%s" % (ref[0][0], ref[1]))
        names = {name for r in chain if r[0][0] != "<" for name in self.klass(r)["members"] if name.startswith("test")}
        names = sorted(n for n in names if self.callable_member(*self.lookup(ref, n)))
        return names or (["runTest"] if self.lookup(ref, "runTest") else [])

    def is_testcase(self, ref):
        chain = self.mro(ref)
        if any(r[0] == "<root>" for r in chain):
            return True
        if any(r[0] == "<unknown>" for r in chain):
            raise Unresolved("unknown base under %s.%s" % (ref[0][0], ref[1]))
        return False

    # Discovery ----------------------------------------------------------------------
    def _discover(self):
        files, subdirectories = collections.defaultdict(set), collections.defaultdict(set)
        for path in self.tree.blobs:
            parent, _, name = path.rpartition("/")
            files[parent].add(name)
            while parent:
                above, _, child = parent.rpartition("/")
                subdirectories[above].add(child)
                parent = above
        modules, pending = [], [""]
        while pending:  # unittest discover(".", top_level_dir="."): test*.py files, then packages only
            directory = pending.pop(0)
            prefix = directory + "/" if directory else ""
            modules += [prefix + name for name in sorted(files[directory])
                        if VALID_MODULE.match(name) and name.startswith("test")]
            for child in sorted(subdirectories[directory]):
                if "__init__.py" not in files[prefix + child]:
                    continue
                if not re.fullmatch(r"[_a-zA-Z]\w*", child):
                    self.unresolved.append({"module": prefix + child, "reason": "package name is not importable"})
                    continue
                if "load_tests" in self.tree.summary(prefix + child + "/__init__.py", deep=False).get("functions", {}):
                    self.unresolved.append({"module": prefix + child, "reason": "package load_tests"})
                    continue
                pending.append(prefix + child)
        self.scopes.update(path.rpartition("/")[0] for path in modules)
        for path in modules:
            name = path[:-3].replace("/", ".")
            try:
                self._collect((name, path, ()), name)
            except (Unresolved, KeyError, ValueError) as error:
                self.unresolved.append({"module": path, "reason": str(error)})
        if not self.executions and not self.unresolved:
            self.unresolved.append({"module": "<tree>", "reason": "empty discovered population"})

    def _collect(self, module, origin):
        summary = self.summary(module[1])
        if "error" in summary:
            raise Unresolved(summary["error"])
        self.collisions += [{"rule": rule, "where": module[1] + "::" + where, "detail": detail}
                            for rule, where, detail in summary["collisions"]]
        namespace = self.namespace(module)
        load_tests = summary["load_tests"]
        selected = []
        if load_tests is None:
            for name in sorted(namespace):
                binding = namespace[name]
                if binding[0] == "class":
                    ref = (binding[1], binding[2])
                    if self.klass(ref)["conditional"]:
                        raise Unresolved("conditionally defined class " + ref[1])
                    if self.is_testcase(ref):
                        selected += [(ref, method) for method in self.test_names(ref)]
                elif binding[0] == "unknown" and binding[1].rpartition(".")[2][:1].isupper():
                    raise Unresolved("unresolved class-like name " + binding[1])
        elif "unresolved" in load_tests:
            raise Unresolved(load_tests["unresolved"])
        else:
            for op in load_tests["ops"]:
                binding = namespace.get(op[1], ("unknown", op[1]))
                if op[0] == "modules":
                    if binding[0] != "dynamic" or isinstance(binding[1], dict):
                        raise Unresolved("load_tests module %s is not statically loadable" % op[1])
                    for loaded in binding[1]:
                        roots = (loaded["root"],) if loaded["root"] else ()
                        self.scopes.add(loaded["root"] or loaded["path"].rpartition("/")[0])
                        self._collect((loaded["dynamic"], loaded["path"], roots), origin)
                elif binding[0] == "class":
                    ref = (binding[1], binding[2])
                    selected += [(ref, m) for m in (self.test_names(ref) if op[0] == "case" else [op[2]])]
        for ref, method in selected:
            found = self.lookup(ref, method)
            if found is None:
                raise Unresolved("load_tests names a missing method %s" % method)
            definer, member = found
            path = definer[0][1]
            alias = member["kind"] == "assign" and "ref" in member and member["ref"] in self.klass(definer)["members"]
            body = self.klass(definer)["members"][member["ref"]] if alias else member
            self.executions.append({
                "id": "%s.%s.%s" % (ref[0][0], ref[1], method), "origin": origin, "cls": ref, "method": method,
                "definer": definer, "site": "%s:%d" % (path, body["line"]), "content": body["content"],
                "alias_of": member["ref"] if alias else None, "member": body})

    # Effective fixture --------------------------------------------------------------
    def context(self, execution):
        key = (execution["cls"], execution["method"])
        if key in self._contexts:
            return self._contexts[key]
        cls = execution["cls"]
        entries, flags, visited = set(), set(), set()
        stack = [("test", execution["definer"], execution["member"], execution["definer"][0])]
        for hook in HOOKS:
            found = self.effective(cls, hook)
            if found:
                stack.append(("hook." + hook, found[0], found[1], found[0][0]))
        module = cls[0]
        for hook in ("setUpModule", "tearDownModule"):
            if hook in self.summary(module[1])["functions"]:
                stack.append(("module." + hook, None, self.summary(module[1])["functions"][hook], module))
        while stack:
            role, owner, member, module = stack.pop()
            node_key = (module[1], owner[1] if owner else "", member.get("line"))
            if node_key in visited:
                continue
            visited.add(node_key)
            if role != "test":
                entries.add((role, member["content"] or "%s:%s" % (module[1], member.get("line"))))
            if member["kind"] != "def":
                continue
            flags.update(member["flags"])
            for name in member["refs"]["self"]:
                found = self.effective(cls, name)
                if found is None:
                    entries.add(("self." + name, None))
                else:
                    stack.append(("self." + name, found[0], found[1], found[0][0]))
            for name in member["refs"]["super"]:
                found = self.effective(cls, name, owner) if owner else None
                if found:
                    stack.append(("super." + name, found[0], found[1], found[0][0]))
            for name in member["refs"]["name"]:
                binding = self.resolve(module, name)
                local = binding[0] in ("function", "data", "class") and self.in_scope(binding[1][1])
                if local and binding[0] == "class":
                    entries.add(("name." + name, self.klass((binding[1], binding[2]))["content"]))
                elif local:
                    target = self.summary(binding[1][1])["functions" if binding[0] == "function"
                                                             else "assigns"].get(binding[2])
                    if target is not None:
                        stack.append(("name." + name, None, target, binding[1]))
                elif binding[0] != "unknown":
                    where = binding[1][0] if isinstance(binding[1], tuple) else str(binding[1])
                    suffix = "." + binding[2] if len(binding) > 2 else ""
                    entries.add(("name." + name, "%s:%s%s" % (binding[0], where, suffix)))
        result = (frozenset(entries), frozenset(flags), frozenset(visited))
        self._contexts[key] = result
        return result

    def in_scope(self, path):
        return any(path.startswith(scope + "/") or path.rpartition("/")[0] == scope for scope in self.scopes)


def _difference(left, right):
    roles = sorted({role for role, _ in left ^ right})
    if any(r.startswith(("hook.setUp", "hook.asyncSetUp", "module.setUp")) for r in roles):
        label = "different class setup"
    elif any(r.startswith(("hook.tearDown", "hook.asyncTearDown", "hook.doCleanups", "module.tearDown"))
             for r in roles):
        label = "differing teardown"
    else:
        label = "different helper or attribute"
    return "%s (%s)" % (label, ", ".join(roles[:6]))


def compare(analysis, candidate, owner, readers):
    """Verdict for `candidate` against a prior `owner` execution."""
    left, right = analysis.context(candidate), analysis.context(owner)
    if candidate["id"] in readers:
        return "distinct", "exact-ID reader " + readers[candidate["id"]]
    flags = left[1] | right[1]
    if "name_dispatch" in flags or ("class_dispatch" in flags and candidate["cls"] != owner["cls"]):
        return "distinct", "test-name or class dispatch"
    if "dynamic_attribute" in flags:
        return "unresolved", "dynamic attribute access; fixture cannot be resolved statically"
    if left[0] == right[0]:
        return "duplicate-candidate", "same body under the same effective fixture"
    return "distinct", _difference(left[0], right[0])


def owners_of(analysis, execution, readers, by_body):
    """Ranked prior owners of one execution: inherited, shared or aliased defs, then equivalent bodies."""
    hits = []
    same_def = [e for e in analysis.executions if e is not execution and e["site"] == execution["site"]
                and e["content"] == execution["content"]]
    ancestors = analysis.mro(execution["cls"])
    for other in same_def:
        if other["cls"] != execution["cls"] and execution["cls"] in analysis.mro(other["cls"]):
            continue  # a subclass rerun reports against this execution, not the reverse
        relation = "alias" if execution["alias_of"] or other["alias_of"] else\
            "inherited" if other["cls"] in ancestors else "shared"
        verdict, reason = compare(analysis, execution, other, readers)
        hits.append({"id": other["id"], "relation": relation, "verdict": verdict, "reason": reason,
                     "source": other["site"]})
    for other in by_body.get(execution["content"], ()):
        if other is execution or other["site"] == execution["site"]:
            continue
        verdict, reason = compare(analysis, execution, other, readers)
        hits.append({"id": other["id"], "relation": "equivalent", "verdict": verdict, "reason": reason,
                     "source": other["site"]})
    for loop in execution["member"].get("loops", []):
        hits.append({"id": execution["id"], "relation": "parameter", "verdict": "duplicate-candidate",
                     "reason": "repeated parameter %s" % ", ".join(loop["repeated"]),
                     "source": "%s:%d" % (execution["definer"][0][1], loop["line"])})
    for name in execution["member"].get("iterated", []):
        target = analysis.lookup(execution["cls"], name[5:]) if name.startswith("self.") else None
        member = target[1] if target else analysis.summary(execution["definer"][0][1])["assigns"].get(name)
        if member and member.get("repeated"):
            hits.append({"id": execution["id"], "relation": "parameter", "verdict": "duplicate-candidate",
                         "reason": "repeated parameter %s in %s" % (", ".join(member["repeated"]), name),
                         "source": "%s:%d" % (execution["definer"][0][1], member["line"])})
    order = {"duplicate-candidate": 0, "unresolved": 1, "distinct": 2}
    hits.sort(key=lambda hit: (order[hit["verdict"]], hit["relation"] != "inherited", hit["id"]))
    return hits


def exact_readers(tree, ids):
    """Code that names an execution ID exactly selects it; that ID is an independent consumer."""
    readers = {}
    for path in sorted(tree.blobs):
        if not path.endswith(READER_SUFFIXES) or path.startswith("docs/"):
            continue
        named, text = {}, tree.read(path).decode("utf-8", "replace")
        for match in ID_TOKEN.finditer(text):
            token = match.group(0)
            if token in ids and token not in named and not _defines(tree, path, token):
                named[token] = "%s:%d" % (path, text.count("\n", 0, match.start()) + 1)
        if len(named) <= POPULATION_RECORD:  # a whole-population profile selects nothing in particular
            for token, where in named.items():
                readers.setdefault(token, where)
    return readers


def _defines(tree, path, token):
    return path.endswith(".py") and token.split(".")[:-2] == path[:-3].split("/")


def population(path):
    """Executed IDs from a native final.json (results[].test_durations) or a timings CSV."""
    text = Path(path).read_text()
    if path.endswith(".json"):
        document = json.loads(text)
        return {k: v for result in document["results"] for k, v in result["test_durations"].items()}
    rows = csv.DictReader(text.splitlines())
    return {row["test_id"]: row for row in rows}


def seconds_of(durations, column, test_id):
    value = durations.get(test_id)
    if isinstance(value, dict):
        value = value.get(column) or None
    return float(value) if value is not None else None


def _check_population(analysis, measured, label, reasons):
    static = {execution["id"] for execution in analysis.executions}
    if measured is not None and static != set(measured):
        reasons.append("%s static census disagrees with native population: %d missing, %d extra (e.g. %s)" % (
            label, len(set(measured) - static), len(static - set(measured)),
            sorted(set(measured) ^ static)[:3]))


def review(base_tree, head_tree, durations=None, column="D_s", base_population=None, head_population=None):
    durations = durations or {}
    head = Analysis(head_tree)
    reasons = ["head unresolved %s: %s" % (u["module"], u["reason"]) for u in head.unresolved]
    reasons += ["stale index entry for " + path for path in head_tree.stale]
    _check_population(head, head_population, "head", reasons)
    by_body = collections.defaultdict(list)
    for execution in head.executions:
        by_body[execution["content"]].append(execution)
    base, subjects = None, []
    if base_tree is not None:
        base = Analysis(base_tree)
        reasons += ["base unresolved %s: %s" % (u["module"], u["reason"]) for u in base.unresolved]
        reasons += ["stale index entry for " + path for path in base_tree.stale]
        _check_population(base, base_population, "base", reasons)
        new = [e for e in head.executions if e["id"] not in base.by_id]
        changed = [e for e in head.executions if e["id"] in base.by_id and
                   e["content"] != base.by_id[e["id"]]["content"]]
    else:
        new = changed = []
    readers = exact_readers(head_tree, {e["id"] for e in head.executions})
    for kind, executions in (("new", new), ("changed", changed)):
        for execution in executions:
            hits = owners_of(head, execution, readers, by_body)
            for hit in hits:
                hit["seconds"] = seconds_of(durations, column, hit["id"])
            subjects.append({"subject": execution["id"], "kind": kind, "source": execution["site"],
                             "seconds": seconds_of(durations, column, execution["id"]), "owners": hits})
    if base is not None:
        subjects += _helpers(base, head, durations, column)
    rank = {"duplicate-candidate": 0, "unresolved": 1, "distinct": 2, None: 3}
    subjects.sort(key=lambda s: (min([rank[h["verdict"]] for h in s["owners"]] or [3]),
                                 -(s["seconds"] or 0), s["subject"]))
    base_collisions = {(c["rule"], c["where"]) for c in base.collisions} if base else set()
    collisions = [dict(c, new=(c["rule"], c["where"]) not in base_collisions) for c in head.collisions]
    verdicts = collections.Counter(h["verdict"] for s in subjects for h in s["owners"] if h["verdict"])
    if verdicts["unresolved"]:
        reasons.append("%d owner verdicts unresolved" % verdicts["unresolved"])
    status = "review-required" if reasons else "review" if collisions or verdicts["duplicate-candidate"]\
        or any(s["kind"] == "helper" for s in subjects) else "clean"
    return {"tool": VERSION, "base": base_tree.label if base_tree else None, "head": head_tree.label,
            "status": status, "reasons": reasons, "exact_collisions": collisions, "subjects": subjects,
            "population": {"head": len(head.executions), "base": len(base.executions) if base else None},
            "counts": dict(verdicts, subjects=len(subjects)), "_analysis": head, "_readers": readers}


def _helpers(base, head, durations, column):
    """A changed fixture or helper: every execution that reaches it is a prior owner."""
    changed = []
    for path in sorted(p for p in head.tree.blobs if p.endswith(".py") and head.in_scope(p)):
        head.tree.read(path)  # a directory tree learns its blob IDs on read
        if base.tree.blobs.get(path) == head.tree.blobs[path]:
            continue
        new, old = head.summary(path), base.summary(path) if base.tree.exists(path) else {}
        if "error" in new:
            continue
        entries = [((None, name), member) for name, member in new["functions"].items()]
        entries += [((None, name), member) for name, member in new["assigns"].items()]
        entries += [((cls, name), member) for cls, body in new["classes"].items()
                    for name, member in body["members"].items() if not name.startswith("test")]
        for (cls, name), member in entries:
            before = (old.get("classes", {}).get(cls, {}).get("members", {}) if cls else
                      old.get("functions", {}) if name in old.get("functions", {}) else old.get("assigns", {})).get(name)
            if before is None or before["content"] != member["content"]:
                changed.append((path, cls, name, member))
    subjects, reached = [], collections.defaultdict(list)
    for execution in (e for e in head.executions if changed and e["id"] in base.by_id):
        for key in head.context(execution)[2]:
            reached[key].append(execution)
    for path, cls, name, member in changed:
        owners = reached.get((path, cls or "", member.get("line")), [])
        if not owners:
            continue
        subjects.append({"subject": "%s::%s" % (path, (cls + "." if cls else "") + name), "kind": "helper",
                         "source": "%s:%d" % (path, member["line"]), "seconds": None, "owners": [
                             {"id": e["id"], "relation": "affected", "verdict": None, "reason": "reaches the changed helper",
                              "source": e["site"], "seconds": seconds_of(durations, column, e["id"])}
                             for e in sorted(owners, key=lambda e: (-(seconds_of(durations, column, e["id"]) or 0),
                                                                    e["id"]))]})
    return subjects


def census(result, durations, columns):
    """Whole-tree inherited reruns: executions whose def lives in another executing class."""
    analysis, readers = result["_analysis"], result["_readers"]
    executed = {e["cls"] for e in analysis.executions}
    rows, families = [], collections.Counter()
    for execution in analysis.executions:
        if execution["definer"] == execution["cls"] or execution["definer"] not in executed:
            continue
        owner = analysis.by_id.get("%s.%s.%s" % (execution["definer"][0][0], execution["definer"][1],
                                                 execution["method"]))
        hits = [h for h in owners_of(analysis, execution, readers, {}) if h["relation"] == "inherited"]
        best = hits[0] if hits else {"verdict": "unresolved", "reason": "owner not executed", "id": None}
        rows.append({"id": execution["id"], "owner": owner["id"] if owner else None, "verdict": best["verdict"],
                     "survivor": best["id"], "reason": best["reason"],
                     "seconds": {c: seconds_of(durations, c, execution["id"]) for c in columns}})
        families["%s.%s -> %s.%s" % (execution["definer"][0][0], execution["definer"][1],
                                     execution["cls"][0][0], execution["cls"][1])] += 1
    by_body = collections.defaultdict(list)
    for execution in analysis.executions:
        by_body[execution["content"]].append(execution)
    equivalents = []
    for group in by_body.values():
        sites = sorted({e["site"] for e in group})
        first = {site: min((e for e in group if e["site"] == site), key=lambda e: e["id"]) for site in sites}
        for site in sites[1:]:
            verdict, reason = compare(analysis, first[site], first[sites[0]], readers)
            equivalents.append({"id": first[site]["id"], "owner": first[sites[0]]["id"], "verdict": verdict,
                                "reason": reason})
    return {"executions": len(rows),
            "seconds": {c: round(sum(r["seconds"][c] or 0 for r in rows), 6) for c in columns},
            "verdicts": dict(collections.Counter(r["verdict"] for r in rows)),
            "families": dict(sorted(families.items())), "rows": rows,
            "equivalents": sorted(equivalents, key=lambda row: (row["verdict"], row["id"]))}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--repo", default=".")
    parser.add_argument("--base", help="base commit; omit for a head-only census")
    head = parser.add_mutually_exclusive_group(required=True)
    head.add_argument("--head", help="head commit (the car tip or the composed tree)")
    head.add_argument("--worktree", help="read the head tree from this directory instead of Git")
    parser.add_argument("--timings", help="final.json or timings CSV giving prior case-s by ID")
    parser.add_argument("--timing-column", default="D_s")
    parser.add_argument("--census", action="store_true", help="add the whole-tree inherited rerun census")
    parser.add_argument("--base-population", help="native IDs the base tree must reproduce")
    parser.add_argument("--head-population", help="native IDs the head tree must reproduce")
    parser.add_argument("--cache", help="per-blob summary cache directory")
    args = parser.parse_args(argv)
    try:
        base = Tree(args.repo, args.base, cache=args.cache) if args.base else None
        tip = Tree(args.repo, args.head, cache=args.cache) if args.head else\
            Tree(args.repo, directory=args.worktree, cache=args.cache)
        durations = population(args.timings) if args.timings else {}
        result = review(base, tip, durations, args.timing_column,
                        population(args.base_population) if args.base_population else None,
                        population(args.head_population) if args.head_population else None)
        if args.census:
            columns = [args.timing_column] + [c for c in ("D_s", "N12_312_s", "N12_313_s")
                                              if c != args.timing_column and durations and
                                              isinstance(next(iter(durations.values())), dict)]
            result["census"] = census(result, durations, columns)
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as error:
        print(json.dumps({"tool": VERSION, "status": "invalid", "detail": str(error)}))
        return 2
    print(json.dumps({k: v for k, v in result.items() if not k.startswith("_")}, sort_keys=True))
    return 1 if result["exact_collisions"] else 0


if __name__ == "__main__":
    sys.exit(main())
