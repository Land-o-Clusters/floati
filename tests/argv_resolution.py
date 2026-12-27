"""Resolve what each process launch in a source tree can run, without running it.

The no-listener fence reads argv literals beside a launch. A helper such as
``def _run_git(arguments): subprocess.Popen(arguments)`` keeps the literals at
its callers, so the fence saw nothing there. This module evaluates argv as an
ordered sequence, follows a helper's parameters to every call site, and says so
when it cannot decide the program or the Git verb. Unknown is an answer the
fence must account for; it is never an empty result.

Only two positions matter: the program, and for Git the first word that is not
an option. A path or a ref elsewhere in argv may stay unknown.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional


SUBPROCESS_CALLS = frozenset({"Popen", "call", "check_call", "check_output", "run"})
OS_ARGV_SECOND = frozenset({"execv", "execve", "execvp", "execvpe", "posix_spawn", "posix_spawnp"})
_WRAPPERS = frozenset({"str", "list", "tuple", "Path", "fspath", "abspath", "realpath", "resolve", "as_posix",
                       "expanduser", "deepcopy"})
_GIT_VALUE_OPTIONS = frozenset({"-c", "-C", "--git-dir", "--work-tree", "--namespace"})
_LAUNCHERS = frozenset({"python", "python3", "env", "nice", "nohup", "sudo", "timeout", "xargs", "sh", "bash", "zsh"})
EACH, OPAQUE = "each", "opaque"
_LIMIT = 64
_DEPTH = 12


@dataclass(frozen=True)
class Word:
    """One argv word. ``text`` is None when source alone cannot decide it."""

    text: Optional[str]
    why: str = ""
    splat: bool = False
    needs: Optional[tuple] = None  # (function key, parameter) that a caller could supply


@dataclass
class Function:
    key: tuple
    node: ast.AST
    file: str
    owner: Optional[str]
    outer: Optional["Function"]
    names: dict = field(default_factory=dict)

    @property
    def parameters(self) -> list[str]:
        args = self.node.args
        return [a.arg for a in (*args.posonlyargs, *args.args)]


def _bindings(body: Iterable[ast.AST]) -> dict[str, list[tuple[tuple, ast.AST]]]:
    """Every value a scope gives a name, without entering nested functions.

    A binding is (path, expression). The path says which piece of the
    expression the name holds: an index for unpacking, EACH for a loop, and
    OPAQUE where the source does not say.
    """

    found: dict[str, list[tuple[tuple, ast.AST]]] = {}

    def bind(target: ast.AST, value: ast.AST, path: tuple = ()) -> None:
        if isinstance(target, ast.Name):
            found.setdefault(target.id, []).append((path, value))
        elif isinstance(target, (ast.Tuple, ast.List)):
            starred = any(isinstance(part, ast.Starred) for part in target.elts)
            for index, part in enumerate(target.elts):
                bind(part.value if isinstance(part, ast.Starred) else part, value,
                     path + (OPAQUE if starred else index,))

    pending = list(body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                bind(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bind(node.target, node.value)
        elif isinstance(node, ast.AugAssign):
            bind(node.target, node.value, (OPAQUE,))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            bind(node.target, node.iter, (EACH,))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            bind(node.optional_vars, node.context_expr, (OPAQUE,))
        pending.extend(ast.iter_child_nodes(node))
    return found


class Tree:
    """An index of functions, call sites and imports over one set of files."""

    def __init__(self, sources: dict[str, ast.AST]):
        self.sources = sources
        self.functions: dict[tuple, Function] = {}
        self.by_name: dict[tuple[str, str], list[Function]] = {}
        self.modules: dict[str, dict] = {}
        self.imports: dict[str, dict[str, tuple[str, Optional[str]]]] = {}
        self.calls: dict[str, list[tuple[str, ast.Call, Optional[Function]]]] = {}
        self.attributes: dict[tuple[str, str, str], list[tuple[ast.AST, Function]]] = {}
        self.launches: list[tuple[str, ast.Call, Optional[Function], ast.AST, Optional[ast.AST]]] = []
        self.assigned: dict[str, list[ast.Assign]] = {}
        for file, tree in sources.items():
            self._index(file, tree)

    def _index(self, file: str, tree: ast.AST) -> None:
        self.modules[file] = _bindings(tree.body)
        imports = self.imports.setdefault(file, {})
        package = file.rsplit("/", 1)[0] if "/" in file else ""

        def visit(node: ast.AST, scope: Optional[Function], owner: Optional[str]) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = (file, owner, node.name, node.lineno)
                function = Function(key, node, file, owner, scope, _bindings(node.body))
                self.functions[key] = function
                self.by_name.setdefault((file, node.name), []).append(function)
                scope, owner = function, owner
            elif isinstance(node, ast.ClassDef):
                owner = node.name
            elif isinstance(node, ast.ImportFrom):
                base = package
                for _ in range(max(0, node.level - 1)):
                    base = base.rsplit("/", 1)[0] if "/" in base else ""
                module = (node.module or "").replace(".", "/")
                stem = "/".join(part for part in ((base if node.level else ""), module) if part)
                for alias in node.names:
                    name = alias.asname or alias.name
                    if f"{stem}/{alias.name}.py" in self.sources:
                        imports[name] = (f"{stem}/{alias.name}.py", None)
                    elif stem + ".py" in self.sources:
                        imports[name] = (stem + ".py", alias.name)
            elif isinstance(node, ast.Assign):
                self.assigned.setdefault(file, []).append(node)
                for target in node.targets if scope is not None and scope.owner else ():
                    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                        self.attributes.setdefault((file, scope.owner, target.attr), []).append((node.value, scope))
            elif isinstance(node, ast.Call):
                called = node.func
                name = called.attr if isinstance(called, ast.Attribute) else getattr(called, "id", None)
                if name:
                    self.calls.setdefault(name, []).append((file, node, scope))
                if isinstance(called, ast.Attribute) and isinstance(called.value, ast.Name):
                    self._launch(file, node, scope, called.value.id, called.attr)
            for child in ast.iter_child_nodes(node):
                visit(child, scope, owner)

        visit(tree, None, None)

    def _launch(self, file, node, scope, module, name) -> None:
        keywords = {word.arg: word.value for word in node.keywords}
        if module == "subprocess" and name in SUBPROCESS_CALLS:
            argv = node.args[0] if node.args else keywords.get("args")
            if argv is not None:
                self.launches.append((file, node, scope, argv, keywords.get("executable")))
        elif module == "os" and name in OS_ARGV_SECOND and len(node.args) > 1:
            self.launches.append((file, node, scope, node.args[1], node.args[0]))

    def targets(self, file: str, call: ast.Call, scope: Optional[Function]) -> list[Function]:
        """Functions in this tree that a call expression names."""

        called = call.func
        if isinstance(called, ast.Name):
            local = [f for f in self.by_name.get((file, called.id), ()) if f.owner is None or f.outer is not None]
            if local:
                return local
            origin = self.imports[file].get(called.id)
            return [f for f in self.by_name.get(origin, ()) if f.owner is None] if origin and origin[1] else []
        if isinstance(called, ast.Attribute) and isinstance(called.value, ast.Name):
            receiver = called.value.id
            origin = self.imports[file].get(receiver)
            if origin and origin[1] is None:
                return [f for f in self.by_name.get((origin[0], called.attr), ()) if f.owner is None]
            owner = scope.owner if receiver in {"self", "cls"} and scope is not None else receiver
            return [f for f in self.by_name.get((file, called.attr), ()) if f.owner == owner]
        return []

    def callers(self, function: Function) -> list[tuple[str, ast.Call, Optional[Function]]]:
        """Every call site that can supply this function's parameters."""

        name = function.node.name
        if name == "__init__":
            sites = self.calls.get(function.owner, ())
            return [s for s in sites if s[0] == function.file or self.imports[s[0]].get(function.owner, ("",))[0] == function.file]
        exact = [s for s in self.calls.get(name, ()) if function in self.targets(*s)]
        if function.owner is None:
            return exact + self._called_as_value(function)
        # obj.method(...): the receiver's class is unknown, so accept every
        # call by that name in a file that can hold this class.
        loose = [s for s in self.calls.get(name, ()) if s not in exact and isinstance(s[1].func, ast.Attribute)
                 and not (isinstance(s[1].func.value, ast.Name) and s[1].func.value.id in {"self", "cls", "subprocess", "os"})
                 and (s[0] == function.file or any(o[0] == function.file for o in self.imports[s[0]].values()))]
        return exact + loose

    def _called_as_value(self, function: Function):
        """Calls through a name that holds this function, such as a runner parameter."""

        def holds(node, names):
            if isinstance(node, ast.BoolOp):
                return any(holds(value, names) for value in node.values)
            if isinstance(node, ast.IfExp):
                return holds(node.body, names) or holds(node.orelse, names)
            return (node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else None) in names

        name = function.node.name
        aliases = {function.file: {name}}
        for file, imports in self.imports.items():
            local = {alias for alias, origin in imports.items() if origin == (function.file, name)}
            if local:
                aliases[file] = local
        own = {file: set(names) for file, names in aliases.items()}
        size = -1
        while size != sum(map(len, aliases.values())):
            size = sum(map(len, aliases.values()))
            for file in list(aliases):
                for assign in self.assigned.get(file, ()):
                    if holds(assign.value, aliases[file]):
                        aliases[file].update(getattr(t, "id", getattr(t, "attr", None)) for t in assign.targets)
            for sites in self.calls.values():
                for file, call, scope in sites:
                    names = aliases.get(file)
                    if not names or not any(holds(a, names) for a in (*call.args, *(k.value for k in call.keywords))):
                        continue
                    for target in self.targets(file, call, scope):
                        for parameter in (*target.parameters, *(a.arg for a in target.node.args.kwonlyargs)):
                            given = self.argument(target, parameter, call)
                            if given and holds(given[1], names):
                                aliases.setdefault(target.file, set()).add(parameter)
        return [site for file, names in aliases.items() for alias in names - own.get(file, set()) - {None}
                for site in self.calls.get(alias, ()) if site[0] == file]

    def argument(self, function: Function, name: str, call: ast.Call):
        """(kind, expression) this call passes for one parameter, or None."""

        node = function.node
        for word in call.keywords:
            if word.arg == name:
                return (), word.value
        positions = function.parameters
        if function.owner is not None and positions[:1] in (["self"], ["cls"]):
            positions = positions[1:]
        starred = next((i for i, a in enumerate(call.args) if isinstance(a, ast.Starred)), None)
        if name in positions:
            index = positions.index(name)
            if starred is not None and starred < index or starred == index:
                return (OPAQUE,), call.args[starred].value
            if index < len(call.args):
                return (), call.args[index]
        elif node.args.vararg is not None and node.args.vararg.arg == name:
            rest = ast.Tuple(elts=list(call.args[len(positions):]), ctx=ast.Load())
            return (), rest
        defaults = dict(zip([a.arg for a in (*node.args.posonlyargs, *node.args.args)][::-1], node.args.defaults[::-1]))
        defaults.update({a.arg: d for a, d in zip(node.args.kwonlyargs, node.args.kw_defaults) if d is not None})
        return ("default", defaults[name]) if name in defaults else None


class Reader:
    """Evaluate argv expressions under known parameter bindings."""

    def __init__(self, tree: Tree):
        self.tree = tree

    def _definitions(self, name: str, file: str, scope: Optional[Function], env: dict):
        """Yield (how, expression, file, scope, env) for a name, or a missing parameter."""

        current = scope
        while current is not None:
            found = [(how, value, file, current, env) for how, value in current.names.get(name, ())]
            node = current.node.args
            every = {a.arg for a in (*node.posonlyargs, *node.args, *node.kwonlyargs)}
            if node.vararg is not None:
                every.add(node.vararg.arg)
            if name in every:
                bound = env.get((current.key, name))
                if bound is not None:
                    # A caller found by settle() reads the whole chain, so a
                    # binding added further out is visible through this one.
                    found.append((*bound[:4], env if bound[4] is None else bound[4]))
                else:
                    found.append(("missing", (current.key, name), file, current, env))
                    default = self.tree.argument(current, name, ast.Call(func=ast.Name("_"), args=[], keywords=[]))
                    if default is not None and default[0] == "default":
                        found.append(((), default[1], current.file, None, {}))
            if found:
                return found
            current = current.outer
        if name in self.tree.modules.get(file, {}):
            return [(how, value, file, None, {}) for how, value in self.tree.modules[file][name]]
        origin = self.tree.imports.get(file, {}).get(name)
        if origin and origin[1] in self.tree.modules.get(origin[0], {}):
            return [(how, value, origin[0], None, {}) for how, value in self.tree.modules[origin[0]][origin[1]]]
        return []

    def _piece(self, node, path, file, scope, env, depth):
        """Follow a binding path to the expressions a name can hold."""

        if not path:
            return [(node, file, scope, env)]
        step, rest = path[0], path[1:]
        if step == OPAQUE or depth > _DEPTH:
            return []
        if isinstance(node, (ast.Tuple, ast.List)):
            if any(isinstance(element, ast.Starred) for element in node.elts):
                return []
            chosen = node.elts if step == EACH else node.elts[step:step + 1]
            return [r for element in chosen for r in self._piece(element, rest, file, scope, env, depth + 1)]
        if isinstance(node, ast.Name):
            return [r for held, value, at, inside, bound in self._definitions(node.id, file, scope, env)
                    if held != "missing"
                    for r in self._piece(value, held + path, at, inside, bound, depth + 1)]
        if isinstance(node, ast.Call):
            if getattr(node.func, "id", None) in {"map", "list", "tuple", "sorted"} and step == EACH and node.args:
                return self._piece(node.args[-1], path, file, scope, env, depth + 1)
            return [r for function in self.tree.targets(file, node, scope)
                    for part in ast.walk(function.node) if isinstance(part, ast.Return) and part.value is not None
                    for r in self._piece(part.value, path, function.file, function,
                                         {**env, **self._bind(function, node, file, scope, env)}, depth + 1)]
        return []

    def _through(self, node: ast.AST, file, scope, env, depth, read):
        """Follow a name, attribute or call one step and read what it holds."""

        if depth > _DEPTH:
            return None
        if isinstance(node, ast.Name):
            results = []
            for how, value, at, inside, bound in self._definitions(node.id, file, scope, env):
                if how == "missing":
                    results.append((Word(None, node.id, read == self.sequence, value),))
                    continue
                pieces = self._piece(value, how, at, inside, bound, depth + 1)
                if not pieces:
                    results.append((Word(None, node.id, read == self.sequence),))
                for piece in pieces:
                    results.extend(read(*piece, depth + 1))
            return results or None
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id == "self" and scope is not None:
                held = self.tree.attributes.get((file, scope.owner, node.attr), ())
                results = [r for value, inside in held for r in read(value, file, inside, {}, depth + 1)]
                return results or None
            origin = self.tree.imports.get(file, {}).get(node.value.id)
            if origin and origin[1] is None and node.attr in self.tree.modules.get(origin[0], {}):
                return [r for _how, value in self.tree.modules[origin[0]][node.attr]
                        for r in read(value, origin[0], None, {}, depth + 1)]
        if isinstance(node, ast.Call):
            results = []
            for function in self.tree.targets(file, node, scope):
                inner = {**env, **self._bind(function, node, file, scope, env)}
                for part in ast.walk(function.node):
                    if isinstance(part, ast.Return) and part.value is not None:
                        results.extend(read(part.value, function.file, function, inner, depth + 1))
            return results or None
        return None

    def _bind(self, function: Function, call: ast.Call, file, scope, env) -> dict:
        """Parameter values from one call. ``env`` None means the reader's own."""

        bound = {}
        args = function.node.args
        names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
        if args.vararg is not None:
            names.append(args.vararg.arg)
        for name in names:
            given = self.tree.argument(function, name, call)
            if given is None:
                continue
            how, value = given
            bound[(function.key, name)] = (
                ((), value, function.file, None, {}) if how == "default" else (how, value, file, scope, env))
        return bound

    def word(self, node: ast.AST, file, scope, env, depth=0) -> list[tuple[Word, ...]]:
        """The alternatives for one argv word, each as a one-word sequence."""

        if isinstance(node, ast.Constant):
            if node.value is None:
                return []  # Nothing can launch None; the other alternatives stand.
            return [(Word(node.value if isinstance(node.value, str) else None, "constant"),)]
        if isinstance(node, ast.IfExp):
            return self.word(node.body, file, scope, env, depth) + self.word(node.orelse, file, scope, env, depth)
        if isinstance(node, ast.BoolOp):
            return [r for value in node.values for r in self.word(value, file, scope, env, depth)]
        if isinstance(node, ast.Attribute) and ast.unparse(node) == "sys.executable":
            return [(Word("python3"),)]
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            right = self.word(node.right, file, scope, env, depth)
            if isinstance(node.op, ast.Div):  # Only a path's last component names the program.
                return right
            left = self.word(node.left, file, scope, env, depth)
            return [(Word(a[0].text + b[0].text if a[0].text is not None and b[0].text is not None else None,
                          ast.unparse(node)),) for a in left for b in right][:_LIMIT]
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and type(node.slice.value) is int:
            chosen = []
            for sequence in self.sequence(node.value, file, scope, env, depth + 1):
                index = node.slice.value
                exact = 0 <= index < len(sequence) and not any(w.splat for w in sequence[:index + 1])
                chosen.append((sequence[index] if exact else Word(
                    None, ast.unparse(node), needs=next((w.needs for w in sequence if w.needs), None)),))
            return chosen
        followed = self._through(node, file, scope, env, depth, self.word)
        if followed:
            return followed[:_LIMIT]
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", None))
            if name == "next" and node.args and isinstance(node.args[0], ast.GeneratorExp):
                inner = node.args[0]
                pieces = self._piece(inner.generators[0].iter, (EACH,), file, scope, env, depth + 1)
                if pieces and len(inner.generators) == 1:
                    return [w for piece in pieces for w in self.word(*piece, depth + 1)][:_LIMIT]
            if name in _WRAPPERS:
                inner = node.args[0] if node.args else getattr(node.func, "value", None)
                if inner is not None:
                    return self.word(inner, file, scope, env, depth + 1)
        return [(Word(None, ast.unparse(node)),)]

    def sequence(self, node: ast.AST, file, scope, env, depth=0) -> list[tuple[Word, ...]]:
        """The alternatives for a whole argv expression."""

        if isinstance(node, (ast.List, ast.Tuple)):
            results = [()]
            for element in node.elts:
                parts = (self.sequence(element.value, file, scope, env, depth + 1) if isinstance(element, ast.Starred)
                         else self.word(element, file, scope, env, depth + 1))
                parts = parts or [(Word(None, ast.unparse(element)),)]
                results = [a + b for a in results for b in parts][:_LIMIT]
            return results
        if isinstance(node, ast.IfExp):
            return self.sequence(node.body, file, scope, env, depth) + self.sequence(node.orelse, file, scope, env, depth)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return [a + b for a in self.sequence(node.left, file, scope, env, depth)
                    for b in self.sequence(node.right, file, scope, env, depth)][:_LIMIT]
        if isinstance(node, (ast.GeneratorExp, ast.ListComp)) and len(node.generators) == 1:
            generator = node.generators[0]
            if ast.dump(node.elt).replace("Store", "Load") == ast.dump(generator.target).replace("Store", "Load"):
                return self.sequence(generator.iter, file, scope, env, depth + 1)
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return [tuple(Word(part) for part in node.value.split())]
        followed = self._through(node, file, scope, env, depth, self.sequence)
        if followed:
            return followed[:_LIMIT]
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {"list", "tuple"} and node.args:
            return self.sequence(node.args[0], file, scope, env, depth + 1)
        return [(Word(None, ast.unparse(node), True),)]


def _git_verdict(words, verbs):
    skip = False
    for word in words:
        if skip:
            skip = False
        elif word.text is None:
            return "verb", word
        elif word.text in _GIT_VALUE_OPTIONS:
            skip = True
        elif not word.text.startswith("-"):
            return ("network", "git " + word.text) if word.text in verbs else ("local", None)
    return "local", None


def _verdict(words: tuple[Word, ...], tools: frozenset, verbs: frozenset):
    """('local', None), ('network', signature), or the undecided position.

    ``program``: the source does not name what runs. ``verb``: Git runs, and the
    source does not name its command.
    """

    program = words[0]
    name = None if program.text is None else program.text.rsplit("/", 1)[-1]
    if name in tools:
        return "network", name
    if name == "git":
        return _git_verdict(words[1:], verbs)
    if name is not None and name not in _LAUNCHERS:
        return "local", None
    # A launcher or an unnamed program: what follows can still say "network".
    for index, word in enumerate(words[1:], 1):
        inner = None if word.text is None else word.text.rsplit("/", 1)[-1]
        if inner == "git":
            return _git_verdict(words[index + 1:], verbs)
        if inner in tools:
            return "network", inner
    if name is None:
        verdict, detail = _git_verdict(words[1:], verbs)
        return (verdict, detail) if verdict == "network" else ("program", program)
    return "local", None


def resolve_launches(sources: dict[str, ast.AST], *, tools: frozenset, verbs: frozenset):
    """(network, unknown) launches over every file, following helper parameters.

    Each network row is (file, function that chose the command, signature).
    Each unknown row is (file, function holding the launch, "program" or
    "verb", undecided source); the source text is for the reader, not a key.
    """

    tree = Tree(sources)
    reader = Reader(tree)
    network: set[tuple[str, str, str]] = set()
    unknown: set[tuple[str, str, str, str]] = set()

    def settle(launch, env, chooser, seen):
        file, _node, inside, argv, executable = launch
        sequences = reader.sequence(argv, file, inside, env)
        if executable is not None:
            programs = reader.word(executable, file, inside, env)
            sequences = [p + (s[1:] if s and not s[0].splat else s) for p in programs for s in sequences][:_LIMIT]
        place = (file, inside.node.name if inside else "<module>")
        sequences = [words for words in sequences if words]
        if not sequences:  # Nothing evaluated is unknown, never clean.
            unknown.add((*place, "program", ast.unparse(argv)))
        for words in sequences:
            kind, detail = _verdict(words, tools, verbs)
            if kind == "network":
                network.add((*chooser, detail))
            if kind in {"network", "local"}:
                continue
            function = tree.functions.get(detail.needs[0]) if detail.needs else None
            sites = [] if function is None or function.key in seen else tree.callers(function)
            if function is None:
                unknown.add((*place, kind, detail.why))
            elif not sites:
                default = tree.argument(function, detail.needs[1], ast.Call(func=ast.Name("_"), args=[], keywords=[]))
                if default is None or default[0] != "default" or ast.unparse(default[1]) == "None":
                    unknown.add((*place, kind, detail.why))
            for at, call, caller in sites:
                bound = reader._bind(function, call, at, caller, None)
                if (function.key, detail.needs[1]) not in bound:
                    unknown.add((*place, kind, detail.why))
                    continue
                settle(launch, {**env, **bound}, (at, caller.node.name if caller else "<module>"),
                       seen | {function.key})

    for launch in tree.launches:
        scope = launch[2]
        settle(launch, {}, (launch[0], scope.node.name if scope else "<module>"), frozenset())
    return network, unknown


def parse_tree(root: Path) -> dict[str, ast.AST]:
    base = root.resolve().parent
    return {path.resolve().relative_to(base).as_posix(): ast.parse(path.read_text(encoding="utf-8"))
            for path in sorted(root.rglob("*.py"))}


def connect_sites(sources: dict[str, ast.AST]) -> set[tuple[str, str, str]]:
    """(file, function, call) for every outgoing socket connection in the tree."""

    found = set()
    for file, tree in sources.items():
        def visit(node, function):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                function = node.name
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                if name in {"connect", "connect_ex", "create_connection", "open_connection", "sendto"}:
                    found.add((file, function, name))
            for child in ast.iter_child_nodes(node):
                visit(child, function)

        visit(tree, "<module>")
    return found
