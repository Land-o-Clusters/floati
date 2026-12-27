"""What a person at a terminal reads from `floati setup`, against what setup then does."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest
from unittest.mock import patch

from floati.cli import main
from tests.temp_roots import REAL_TEMP_ROOT


class Terminal(io.StringIO):
    def isatty(self):
        return True


class SetupCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        # A home that needs quoting: a printed command must still paste.
        self.home = Path(temp.name).resolve() / "Ana's Mac"
        self.home.mkdir()
        self.root = self.home / "floati-demo"
        self.hooks = self.home / ".codex/hooks.json"
        self.waiter = self.home / ".local/share/floati/waiter"
        environment = patch.dict("os.environ", {"HOME": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("CODEX_HOME", None)

    def run_words(self, words, stream):
        with contextlib.redirect_stdout(stream):
            code = main(words)
        return code, stream.getvalue()

    def screen(self, *words, expected=0):
        code, text = self.run_words(["setup", *words], Terminal())
        self.assertEqual(expected, code, text)
        return text

    def record(self, *words, expected=0):
        code, text = self.run_words(["setup", *words], io.StringIO())
        self.assertEqual(expected, code, text[:400])
        return json.loads(text)["evidence"]

    def commands(self, text):
        return [shlex.split(line) for line in text.splitlines() if line.startswith("  floati ")]

    def codex(self):
        return ("--root", str(self.root), "--seat", "codex", "--session", "demo-codex", "--hook", "codex")

    def files(self, folder):
        return [path for path in folder.rglob("*") if path.is_symlink() or path.is_file()]


class SetupScreenTests(SetupCase):
    def test_the_screen_names_the_folders_the_hook_and_the_command_that_then_does_it(self):
        self.hooks.parent.mkdir()
        self.hooks.write_text('{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"say done"}]}]}}')
        text = self.screen(*self.codex())
        self.assertLess(len(text.splitlines()), 30, text)
        self.assertFalse(self.root.exists())
        (program, *words), = self.commands(text)
        self.assertEqual("floati", program)
        code, done = self.run_words(words, Terminal())
        self.assertEqual(0, code, done)

        counted = {folder: int(count) for count, folder in re.findall(r"(?m)^ +(\d+) in (/.*?)(?: \([a-zA-Z ]+\))?$", text)}
        self.assertEqual({str(self.root), str(self.waiter), str(self.hooks.parent),
                          str(self.hooks.parent / "skills/boot-seat"), str(self.hooks.parent / "skills/teardown-seat")},
                         set(counted))
        self.assertEqual(len(self.files(self.root)) , counted[str(self.root)])
        self.assertEqual(len(self.files(self.waiter)), counted[str(self.waiter)])
        self.assertIn(f"Floati will write {sum(counted.values())} files.", text)

        foreign, owned = json.loads(self.hooks.read_text())["hooks"]["Stop"]
        self.assertIn("\n  " + owned["hooks"][0]["command"] + "\n", text)
        self.assertNotIn("say done", text)
        self.assertEqual("say done", foreign["hooks"][0]["command"])
        self.assertIn(f"The hook is added to {self.hooks}.", text)

        # The undo command on the next screen works as printed too.
        (program, *undo), = self.commands(done)
        code, gone = self.run_words(undo, Terminal())
        self.assertEqual(0, code, gone)
        self.assertIn("say done", self.hooks.read_text())
        self.assertNotIn("Watching Floati bus", self.hooks.read_text())
        self.assertFalse(any(text.lstrip().startswith("{") for text in (done, gone)))

    def test_a_pipe_gets_the_record_as_before(self):
        preview = self.record(*self.codex())
        self.assertEqual({"state", "root", "seat", "executable", "executable_status", "executable_note", "workspace",
                          "hooks", "files", "directories", "temporary_files", "confirmation"}, set(preview))
        self.assertEqual({"hooks_path", "preimage", "target", "consequence", "native_trust"},
                         set(preview["hooks"]["codex"]))
        installed = self.record(*self.codex(), "--confirm", preview["confirmation"])
        self.assertEqual({**preview, "state": "installed"}, installed)

    def test_each_harness_gets_its_own_hook_or_the_sentence_that_there_is_none(self):
        for seat in ("claude", "codex", "cursor", "zcode"):
            for hook in ((), ("--hook", seat)):
                with self.subTest(seat=seat, hook=bool(hook)):
                    text = self.screen("--root", str(self.root), "--seat", seat, "--session", "demo", *hook)
                    self.assertEqual(not hook, "This installs no hook" in text, text)
                    (_program, *words), = self.commands(text)
                    code, done = self.run_words(words, Terminal())
                    self.assertEqual(0, code, done)
                    self.assertIn(str(self.root / "nodes" / seat), done)
                    self.screen("--root", str(self.root), "--teardown")

    def test_a_refusal_is_sentences_too(self):
        text = self.screen("--root", str(self.home / "absent/demo"), "--seat", "codex", "--session", "demo", expected=20)
        self.assertNotIn("{", text)
        self.assertEqual(2, len(text.splitlines()), text)


# What Floati 0.2.0 to 0.2.4 wrote as the Codex skill `boot-seat`, for a Floati in "/opt/my tools".
SHIPPED_SKILL = """---
name: boot-seat
description: Boot the current declared Floati seat only on an explicit owner request.
---

<!-- generated by floati node prompts (codex shared boot prompt)
     hand edits are overwritten -->

# boot-seat

Run from the current seat workspace containing its governed `SEAT.json`.
The product resolves the root and node from that declaration and the registry.
An optional node argument is only an assertion; never choose another root or node.
If this chat is rooted elsewhere, stop and present the product's rooting remedy; open the declared seat workspace \
before retrying.
Read the harness's actual current session id from its native runtime evidence. Pass it explicitly as `--session \
SESSION`; never invent or omit a session id.
Pass an optional asserted node as `--node NODE`; omit that option when absent.
Read command arguments from the current owner message.

Run `'/opt/my tools/scripts/floati' node boot` with the options resolved above.
Read the single JSON artifact and its receipts. Present a typed refusal and its remedy unchanged; report success only \
when the artifact proves it.
"""


class PersonalSkillTests(SetupCase):
    """A Codex skill that only shares its name with one of Floati's is the person's."""

    def skill(self, name, text, *extra):
        folder = self.hooks.parent / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
        for note in extra:
            (folder / note).write_text("mine\n", encoding="utf-8")
        return folder

    def refusal(self):
        return self.screen(*self.codex(), expected=20)

    def test_setup_never_tells_a_person_to_delete_their_own_skill(self):
        mine = "---\nname: mine\ndescription: Books my seat on a boat.\n---\n\nAsk which boat.\n"
        for name, text, extra in (("boot-seat", mine, ["notes.md"]), ("teardown-seat", mine, []),
                                  ("boot-seat", SHIPPED_SKILL, ["notes.md"]),
                                  ("boot-seat", SHIPPED_SKILL + "Ask me twice.\n", [])):
            with self.subTest(name=name, extra=extra, text=text[-20:]):
                folder = self.skill(name, text, *extra)
                before = {path: path.read_bytes() for path in self.files(self.home)}
                self.assertEqual(
                    f"You already have a skill named {name} in {folder.parent}. Floati does not touch it.\n"
                    "Rename it, then run setup again.\n", self.refusal())
                self.assertEqual(before, {path: path.read_bytes() for path in self.files(self.home)})
                renamed = folder.rename(folder.with_name("my-" + name))
                self.assertEqual(1, len(self.commands(self.screen(*self.codex()))))
                shutil.rmtree(renamed)

    def test_the_text_of_an_earlier_release_is_known_as_floatis_own(self):
        folder = self.skill("boot-seat", SHIPPED_SKILL)
        said = self.refusal()
        self.assertIn("An earlier Floati setup left files", said)
        self.assertEqual(["rm", "-r", str(folder)], shlex.split(said.strip().rpartition("run: ")[2]))

    def test_a_personal_skill_beside_leftovers_of_floati_is_in_no_removal_command(self):
        mine = self.skill("teardown-seat", "My own.\n")
        self.skill("boot-seat", SHIPPED_SKILL)
        self.assertNotIn("rm -r", self.refusal())
        mine.rename(mine.with_name("mine"))
        self.assertNotIn("teardown-seat", self.refusal())


class OlderDemoTests(SetupCase):
    """A demo as Floati 0.2.3 left it: the same files, without the record of who owns the shared folder."""

    def older(self, before=None):
        if before is not None:
            self.hooks.parent.mkdir()
            self.hooks.write_text(before)
        preview = self.record(*self.codex())
        self.record(*self.codex(), "--confirm", preview["confirmation"])
        owner = self.waiter / ".floati-setup-owner.json"
        receipt = self.root / ".floati-setup.json"
        document = json.loads(receipt.read_text())
        document["files"] = [row for row in document["files"] if row["path"] != str(owner)]
        receipt.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n")
        owner.unlink()

    def snapshot(self):
        return {path: os.readlink(path) if path.is_symlink() else path.read_bytes() for path in self.files(self.home)}

    def test_only_the_hook_of_this_root_goes_and_the_rest_is_named(self):
        self.older('{"hooks":{"Stop":[]}}')
        document = self.hooks.read_text()
        # The hook of another fleet: the same program with another root, spaced as a person would.
        entry, = json.loads(document)["hooks"]["Stop"]
        entry["hooks"][0]["command"] = entry["hooks"][0]["command"].partition(" --root ")[0] + " --root /other"
        other = json.dumps(entry, indent=1)
        self.hooks.write_text(document.replace('"Stop":[', '"Stop":[' + other + " , "))
        before = self.snapshot()

        text = self.screen("--root", str(self.root), "--unwire")
        self.assertEqual(before, self.snapshot())
        owned = json.loads(self.hooks.read_text())["hooks"]["Stop"][1]["hooks"][0]["command"]
        self.assertIn("\n  " + owned + "\n", text)
        self.assertNotIn("/other", text)
        (_program, *words), = self.commands(text)
        code, done = self.run_words(words, Terminal())
        self.assertEqual(0, code, done)
        after = self.snapshot()
        self.assertEqual({"hooks": {"Stop": [json.loads(other)]}}, json.loads(after.pop(self.hooks)))
        self.assertIn(other, self.hooks.read_text())
        before.pop(self.hooks)
        self.assertEqual(before, after)
        for kept in (self.waiter, self.hooks.parent / "skills/boot-seat", self.hooks.parent / "skills/teardown-seat"):
            self.assertIn("\n  " + str(kept) + "\n", done)
        self.assertEqual("unwired", self.record("--root", str(self.root), "--unwire")["state"])

    def test_what_may_be_removed_leaves_out_a_skill_of_the_person(self):
        self.older()
        mine = self.hooks.parent / "skills/boot-seat"
        (mine / "SKILL.md").write_text("My own.\n")
        kept = self.record("--root", str(self.root), "--unwire")["kept"]
        self.assertEqual([str(self.waiter), str(mine.with_name("teardown-seat"))], kept)

    def test_a_new_demo_says_how_to_clear_the_old_one_until_it_can_start(self):
        self.older()
        second = ("--root", str(self.home / "second"), "--seat", "codex", "--session", "demo", "--hook", "codex")
        for _step in range(4):
            code, text = self.run_words(["setup", *second], Terminal())
            if code == 0:
                break
            command = shlex.split(text.strip().rpartition("run: ")[2])
            if command[0] == "rm":
                self.assertEqual(["rm", "-r"], command[:2])
                for folder in command[2:]:
                    self.assertTrue(Path(folder).is_relative_to(self.home), folder)
                    shutil.rmtree(folder)
                continue
            code, shown = self.run_words(command[1:], Terminal())
            self.assertEqual(0, code, shown)
            (_program, *words), = self.commands(shown)
            self.assertEqual(0, self.run_words(words, Terminal())[0])
        self.assertEqual(0, code, text)
        (_program, *words), = self.commands(text)
        self.assertEqual(0, self.run_words(words, Terminal())[0])

    def test_the_hook_goes_even_when_the_demo_folder_is_already_deleted(self):
        self.older()
        shutil.rmtree(self.root)
        preview = self.record("--root", str(self.root), "--unwire")
        self.assertEqual("setup_record_missing", preview["reason"])
        self.record("--root", str(self.root), "--unwire", "--confirm", preview["confirmation"])
        self.assertEqual([], json.loads(self.hooks.read_text())["hooks"]["Stop"])
        self.assertFalse(self.root.exists())
        refused = self.record("--root", str(self.root), "--unwire", expected=20)
        self.assertEqual("setup_receipt_missing", refused["code"])

    def test_a_token_is_only_good_for_the_hooks_it_showed(self):
        self.older()
        token = self.record("--root", str(self.root), "--unwire")["confirmation"]
        self.hooks.write_text(self.hooks.read_text().replace('{"hooks"', '{"note":1,"hooks"', 1))
        before = self.snapshot()
        refused = self.record("--root", str(self.root), "--unwire", "--confirm", token, expected=20)
        self.assertEqual("setup_confirmation_changed", refused["code"])
        self.assertEqual(before, self.snapshot())

    def test_an_entry_that_a_person_extended_stays(self):
        self.older()
        document = json.loads(self.hooks.read_text())
        document["hooks"]["Stop"][0]["hooks"].append({"type": "command", "command": "mine"})
        self.hooks.write_text(json.dumps(document))
        before = self.snapshot()
        self.assertEqual("setup_teardown_changed", self.record("--root", str(self.root), "--unwire", expected=20)["code"])
        self.assertEqual(before, self.snapshot())

    def test_a_current_demo_and_teardown_take_no_token(self):
        preview = self.record(*self.codex())
        self.record(*self.codex(), "--confirm", preview["confirmation"])
        before = self.snapshot()
        for action in ("--unwire", "--teardown"):
            refused = self.record("--root", str(self.root), action, "--confirm", preview["confirmation"], expected=20)
            self.assertEqual("setup_teardown_arguments", refused["code"])
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    unittest.main()
