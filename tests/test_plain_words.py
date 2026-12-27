"""Stamps, ruling names and inside names stay out of everything a command can print.

Every sentence Floati prints is a string in its source or one of the copy tables, so
the source is read instead of a sample of commands. What is not printed is skipped by
its place in the code: docstrings, the review column of the copy table, and the guards
that look for a draft mark in a person's own files.
"""
import ast
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from floati.codex_hook_install import STOP_HOOK_CHANGE_CONSEQUENCE
from floati.codex_hook_trust import STOP_HOOK_BANNER_TEMPLATE
from tests.temp_roots import REAL_TEMP_ROOT

ROOT = Path(__file__).resolve().parents[1]

# The public tree must not spell a seat name, not even here.
_SEAT = bytes.fromhex("6661626c65").decode("ascii")
INSIDE = re.compile(
    rf"DRAFT|OPUS|RULED|{_SEAT.upper()}|\b{_SEAT.title()}\b"  # review stamps and who gave them
    r"|(?<![\w/-])\b(?:un)?[Rr]uled\b(?! out)|\b[Rr]uling\b"
    r"|§|\bAm\.\d"
    r"|(?<![\w/.<-])(?!UTF-|SHA-|ISO-|RFC-|OSC-)[A-Z][A-Z0-9]+(?:-[A-Z0-9]+)*-\d+[a-z]?\b"  # a ruling: BL-11, LEDGER-1
    r"|Puddle's|(?<!\w)/boardbus"
)

# Refusals of durable records are compared word for word with a recorded sample
# (tests/test_validate_record_golden.py), so these two wait for a reviewed new sample.
RECORDED = frozenset({
    "workspace must be the ruled absolute path derived from the work id",
    "source_id must use the ruled local-file or GitHub issue shape",
})

# Shown only where the Codex gateway is installed, which brings /boardbus with it. That
# another install does not get them is proven in tests/test_printed_commands.py.
GATEWAY_ONLY = frozenset({STOP_HOOK_CHANGE_CONSEQUENCE, STOP_HOOK_BANNER_TEMPLATE, ", then /boardbus"})


def _name(call):
    return getattr(call.func, "id", getattr(call.func, "attr", ""))


def _copy_row(node):
    """A (key, sentence, surface) row that a loop registers later."""
    return (isinstance(node, ast.Tuple) and len(node.elts) == 3 and isinstance(node.elts[0], ast.Constant)
            and re.fullmatch(r"[a-z_]+(\.[a-z0-9_]+)+", str(node.elts[0].value)))


def printable_strings(tree):
    """Each string of one module that can reach a person, with its line."""
    skipped, surfaces = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                skipped.add(id(first.value))
        hidden = ()
        if isinstance(node, ast.FunctionDef) and node.name == "copy_ledger_markdown":
            hidden = node.body  # the review table itself
        elif isinstance(node, ast.Call) and _name(node) == "startswith":
            hidden = node.args
        elif _copy_row(node) or isinstance(node, ast.Call) and _name(node) == "register":
            hidden = (node.elts if isinstance(node, ast.Tuple) else node.args)[2:]
            surfaces.update(part.id for argument in hidden for part in ast.walk(argument) if isinstance(part, ast.Name))
        skipped.update(id(part) for argument in hidden for part in ast.walk(argument))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in surfaces for target in node.targets):
            skipped.update(id(part) for part in ast.walk(node.value))
    return [(node.lineno, node.value) for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skipped]


class PlainWordsTests(unittest.TestCase):
    maxDiff = None

    def found_in(self, source, name="planted.py"):
        return [f"{name}:{line}: {text.strip()[:160]}" for line, value in printable_strings(ast.parse(source))
                if value not in RECORDED for text in value.splitlines()
                if INSIDE.search(text.replace("/boardbus", "") if value in GATEWAY_ONLY else text)]

    def test_no_source_string_carries_an_inside_name(self):
        found = []
        for path in sorted((ROOT / "floati").rglob("*.py")):
            found += self.found_in(path.read_text(encoding="utf-8"), str(path.relative_to(ROOT)))
        self.assertEqual([], found)

    def test_no_copy_table_value_carries_one(self):
        from floati.copy import _ENTRIES, copy_ledger_markdown

        copy_ledger_markdown()
        self.assertGreater(len(_ENTRIES), 500)
        self.assertEqual([], [key for key, (value, _surface) in _ENTRIES.items() if INSIDE.search(value)])

    def test_the_search_sees_what_it_is_for(self):
        for planted in ('print("DRAFT - Peer agent")', 'x = {"text": f"never touched (LEDGER-1 c) {y}"}',
                        'refuse("a", "run /boardbus")', 'refuse("a", "not a ruled profile")',
                        'BANNER = "trust Puddle\'s Stop hook"', 'say("k", "gone (LC-1 §1 BOARD)", "surface")'):
            with self.subTest(planted=planted):
                self.assertEqual(1, len(self.found_in(planted)))
        for allowed in ('register("k", "Mail is waiting.", "doorbell; DRAFT-OPUS 2026-10-28")', '"""BL-11 says so."""',
                        'line.startswith("DRAFT - ")', 'print("cannot be ruled out")', 'print("SHA-256 of UTF-8 text")',
                        'code = "acp_method_unruled"'):
            with self.subTest(allowed=allowed):
                self.assertEqual([], self.found_in(allowed))

    def test_the_first_messages_of_a_new_person_are_clean(self):
        temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        home = Path(temp.name).resolve()
        root = str(home / "demo")
        with patch.dict("os.environ", {"HOME": str(home)}):
            from floati.events import EventLog
            from floati.root import FloatiRoot

            for words in (["init", "--root", root], ["register", "--root", root, "one", "--harness", "Codex"],
                          ["register", "--root", root, "two", "--harness", "Claude"]):
                self.printed(words)
            EventLog(FloatiRoot.open_direct_home(root)).send("one", "two", "demo", "a" * 40, "note.md", "Read it.")
            for words in (["inbox", "--root", root, "--as", "two", "--session", "s"], ["board", "--root", root],
                          ["ask", "--help"], ["--help"], ["doctor", "--help"]):
                with self.subTest(words=words):
                    text = self.printed(words)
                    self.assertGreater(len(text), 40)
                    self.assertIsNone(INSIDE.search(text), text)

    def printed(self, words):
        # A process of its own: the board keeps the output stream it saw when it was first loaded.
        result = subprocess.run([sys.executable, "-B", "-m", "floati", *words], cwd=ROOT, env=dict(os.environ),
                                capture_output=True, text=True, timeout=120)
        self.assertEqual("", result.stderr, words)
        return result.stdout


if __name__ == "__main__":
    unittest.main()
