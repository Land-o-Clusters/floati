"""A person names a Python once. The launcher uses it, and nothing else than that person's choice can."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from floati import cross_python
from floati.cross_lan_tls import TlsRuntime
from floati.errors import ProtocolRefusal

SOURCE = Path(__file__).resolve().parents[1]
SHELLS = [shell for shell in ("/bin/sh", "/bin/dash", "/bin/bash") if os.path.exists(shell)]
FAKE = '#!/bin/sh\nprintf "CHOSEN %s\\n" "$FLOATI_LAUNCHER_SOURCE $FLOATI_LAUNCHER_INTERPRETER"\nfor a in "$@"; do printf "<%s>\\n" "$a"; done\n'


class InstallCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="floati cross python ")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.base = Path(cls.temporary.name).resolve()
        cls.install = cls.base / "an install's folder"
        shutil.copytree(SOURCE / "floati", cls.install / "floati", ignore=shutil.ignore_patterns("__pycache__"))
        (cls.install / "scripts").mkdir()
        shutil.copy2(SOURCE / "scripts/floati", cls.install / "scripts/floati")

    def setUp(self):
        self.folder = self.install / ".floati-install"
        self.folder.mkdir(mode=0o700)
        self.addCleanup(self.clear)
        self.file = self.folder / "python"
        self.chosen = self.install / "my $(touch marker) Python"
        self.chosen.write_text(FAKE)
        self.chosen.chmod(0o755)

    def clear(self):
        if self.folder.is_symlink():
            self.folder.unlink()
        shutil.rmtree(self.folder, ignore_errors=True)
        shutil.rmtree(self.install / "elsewhere", ignore_errors=True)

    def save(self, content=None, mode=0o600):
        self.file.write_bytes(os.fsencode(f"{self.chosen}\n" if content is None else content))
        self.file.chmod(mode)

    def launch(self, *arguments, shell="/bin/sh", **environment):
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.base), **environment}
        return subprocess.run([shell, str(self.install / "scripts/floati"), *arguments], cwd=self.install, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def shown(self, run):
        self.assertIn(run.returncode, (0, 35), run.stderr)
        return json.loads(run.stdout)["evidence"]


class LauncherTests(InstallCase):
    def bad_files(self):
        """Every file that nobody's choice could have written, by name."""
        def link():
            self.save()
            self.file.rename(self.folder / "real")
            self.file.symlink_to("real")

        def second_name():
            self.save()
            os.link(self.file, self.folder / "other")

        def linked_folder():
            self.save()
            self.folder.rename(self.install / "elsewhere")
            self.folder.symlink_to("elsewhere")

        def open_folder():
            self.save()
            self.folder.chmod(0o777)

        path = str(self.chosen)
        return {
            "a link": link, "a second name": second_name, "a linked folder": linked_folder, "an open folder": open_folder,
            "the group can write": lambda: self.save(mode=0o620), "everybody can write": lambda: self.save(mode=0o602),
            "two lines": lambda: self.save(f"{path}\n{path}\n"), "a second line without its end": lambda: self.save(f"{path}\nx"),
            "an empty second line": lambda: self.save(f"{path}\n\n"), "no end of line": lambda: self.save(path),
            "empty": lambda: self.save(""), "a relative path": lambda: self.save(f"{self.chosen.name}\n"),
            "a relative path with a folder": lambda: self.save(f"./{self.chosen.name}\n"),
            "a command name": lambda: self.save("python3\n"), "a folder in its place": lambda: self.file.mkdir(),
        }

    def test_the_saved_python_runs_with_the_arguments_untouched(self):
        self.save()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                run = self.launch("send", "two words", "$(touch marker)", "*", shell=shell)
                lines = run.stdout.splitlines()
                self.assertEqual((0, f"CHOSEN saved {self.chosen}"), (run.returncode, lines[0]), run.stderr)
                self.assertEqual(["<send>", "<two words>", "<$(touch marker)>", "<*>"], lines[-4:])
        self.assertEqual([], [*self.base.rglob("marker")], "the path or an argument ran as shell text")

    def test_the_mail_hook_uses_it_too(self):
        self.save()
        for shell in SHELLS:
            with self.subTest(shell=shell):
                lines = self.launch("hook", "relay", "--as", "x", shell=shell).stdout.splitlines()
                self.assertEqual([f"CHOSEN saved {self.chosen}", "<-I>", "<-S>"], lines[:3])

    def test_a_saved_link_is_followed_so_an_update_does_not_lose_it(self):
        (self.install / "opt").symlink_to(self.chosen.name)
        self.addCleanup((self.install / "opt").unlink)
        self.save(f"{self.install / 'opt'}\n")
        self.assertIn(f"CHOSEN saved {self.install / 'opt'}", self.launch("x").stdout)

    def test_the_variable_goes_first_and_stays_strict(self):
        self.save()
        other = self.install / "other"
        other.write_text(FAKE)
        other.chmod(0o755)
        self.addCleanup(other.unlink)
        for shell in SHELLS:
            with self.subTest(shell=shell):
                self.assertIn(f"CHOSEN declared {other}", self.launch("x", shell=shell, FLOATI_PYTHON=str(other)).stdout)
                refused = self.launch("x", shell=shell, FLOATI_PYTHON=str(self.install / "gone"))
                self.assertEqual((20, ""), (refused.returncode, refused.stdout))

    def test_a_bad_file_is_never_used_and_stops_only_cross_machine(self):
        for name in self.bad_files():
            with self.subTest(name):
                self.bad_files()[name]()
                self.assertEqual(cross_python.Choice(None, "unsafe"), cross_python.saved(self.install))
                for shell in SHELLS:
                    ordinary = self.launch("--help", shell=shell)
                    self.assertEqual(0, ordinary.returncode, ordinary.stderr)
                    self.assertTrue(ordinary.stdout.startswith("NAME\n"), ordinary.stdout)
                shown = self.shown(self.launch("cross", "python"))
                self.assertEqual((False, "system"), (shown["works"], shown["source"]))
                self.assertIn(f"this file is not as Floati wrote it: {self.file}.", shown["copy"])
                self.clear()
                self.folder.mkdir(mode=0o700)

    def test_a_python_that_is_gone_or_does_not_start_stops_only_cross_machine(self):
        def gone():
            self.chosen.unlink()

        def not_a_program():
            self.chosen.chmod(0o644)

        def does_not_start():
            self.chosen.write_text("#!/nonexistent/interpreter\n")
            self.chosen.chmod(0o755)

        for make, words in ((gone, "is not there any more"), (not_a_program, "is not there any more"),
                            (does_not_start, "did not start")):
            with self.subTest(make.__name__):
                self.setUp_choice()
                make()
                for shell in SHELLS:
                    ordinary = self.launch("--help", shell=shell)
                    self.assertEqual(0, ordinary.returncode, ordinary.stderr)
                    self.assertTrue(ordinary.stdout.startswith("NAME\n"), ordinary.stdout)
                    shown = self.shown(self.launch("cross", "python", shell=shell))
                    self.assertEqual((False, "system"), (shown["works"], shown["source"]))
                    self.assertIn(words, shown["copy"])
                    self.assertIn(str(self.chosen), shown["copy"])
                    self.assertIn(f"{shlex.quote(str(self.install / 'scripts/floati'))} cross python ", shown["remedy"])

    def setUp_choice(self):
        self.chosen.unlink(missing_ok=True)
        self.chosen.write_text(FAKE)
        self.chosen.chmod(0o755)
        self.save()

    def test_a_library_named_in_the_environment_does_not_reach_it_on_a_mac(self):
        """macOS removes DYLD_ variables where it starts /bin/sh, so the chosen Python never sees them."""
        small = self.install / "small"
        self.addCleanup(shutil.rmtree, small)
        for folder in ("floati", "scripts", ".floati-install"):
            (small / folder).mkdir(parents=True, mode=0o700)
        shutil.copy2(SOURCE / "scripts/floati", small / "scripts/floati")
        (small / "floati/__init__.py").write_text("")
        (small / "floati/__main__.py").write_text(
            "import os\nprint(os.environ['FLOATI_LAUNCHER_SOURCE'], os.environ.get('DYLD_FALLBACK_LIBRARY_PATH'))\n")
        choice = small / ".floati-install/python"
        choice.write_text(f"{sys.executable}\n")
        choice.chmod(0o600)
        run = subprocess.run([str(small / "scripts/floati"), "x"], capture_output=True, text=True, timeout=60,
                             env={"PATH": "/usr/bin:/bin", "HOME": str(self.base), "DYLD_FALLBACK_LIBRARY_PATH": "/planted"})
        self.assertEqual("saved None" if sys.platform == "darwin" else "saved /planted", run.stdout.strip(), run.stderr)

    def test_without_a_choice_nothing_changes(self):
        shown = self.shown(self.launch("cross", "python"))
        self.assertEqual("system", shown["source"])
        self.assertEqual("/usr/bin/python3", shown["python"])

    def test_a_callers_own_word_about_the_source_counts_for_nothing(self):
        shown = self.shown(self.launch("cross", "python", FLOATI_LAUNCHER_SOURCE="saved", FLOATI_LAUNCHER_INTERPRETER="/x"))
        self.assertEqual(("system", "/usr/bin/python3"), (shown["source"], shown["python"]))


class ChoiceTests(InstallCase):
    def setUp(self):
        super().setUp()
        for target, value in ((cross_python, "_install"), (cross_python, "_metadata"), (cross_python, "_by_a_person")):
            patcher = patch.object(target, value, return_value={"_install": self.install, "_metadata": self.folder}.get(value))
            patcher.start()
            self.addCleanup(patcher.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for name in ("FLOATI_PYTHON", "FLOATI_LAUNCHER_SOURCE", "FLOATI_LAUNCHER_INTERPRETER"):
            os.environ.pop(name, None)

    def above(self):
        """This test's own temporary folder may lie in one that everybody can write to, such as \x2ftmp."""
        real = os.lstat
        return patch.object(cross_python.os, "lstat", side_effect=lambda path, **options: real(
            SOURCE if str(self.install).startswith(str(path)) else path, **options))

    def run_python(self, path=None, forget=False):
        return cross_python.run_python(type("Arguments", (), {"path": path, "forget": forget}))

    def refused(self, path):
        with self.assertRaises(ProtocolRefusal) as refusal:
            self.run_python(path)
        self.assertEqual("cross_python_unusable", refusal.exception.code)
        self.assertIn(" cross python ", refusal.exception.remedy)
        self.assertFalse(self.file.exists(), "a refused choice was saved")
        return refusal.exception.detail

    def test_it_saves_the_path_as_given_and_the_launcher_reads_it(self):
        (self.install / "opt").symlink_to(self.chosen.name)
        self.addCleanup((self.install / "opt").unlink)
        given = str(self.install / "opt")
        with patch.object(cross_python, "_replaceable", return_value=None),\
                patch.object(cross_python, "_start_once", return_value=((3, 13), True)):
            for path in (str(self.chosen), given):  # A second choice replaces the first.
                status, evidence, code = self.run_python(path)
                self.assertEqual(("ok", "saved", path, 0), (status, evidence["state"], evidence["python"], code))
        self.assertEqual(os.fsencode(given) + b"\n", self.file.read_bytes())
        self.assertEqual((0o600, 1), (self.file.stat().st_mode & 0o777, self.file.stat().st_nlink))
        self.assertEqual(["python"], [entry.name for entry in self.folder.iterdir()])
        self.assertEqual(cross_python.Choice(given, None), cross_python.saved(self.install))
        self.assertIn(f"CHOSEN saved {given}", self.launch("x").stdout)

    def test_every_refusal_names_its_cause(self):
        open_folder = self.install / "open"
        open_folder.mkdir()
        self.addCleanup(shutil.rmtree, open_folder)
        shutil.copy2(self.chosen, open_folder / "python3")
        open_folder.chmod(0o777)
        self.assertIn("starting with /", self.refused("python3"))
        self.assertIn("starting with /", self.refused("bin/python3"))
        self.assertIn("starting with /", self.refused("/bin/python3\n/bin/sh"))
        for absent in (self.install / "gone", self.install, SOURCE / "README.md"):
            self.assertEqual(f"There is no program at {absent}.", self.refused(str(absent)))
        with self.above():
            self.assertIn(f"Everybody can write to {open_folder},", self.refused(str(open_folder / "python3")))
        with patch.object(cross_python, "_replaceable", return_value=None):
            self.assertEqual(f"This program did not start as a Python: {self.chosen}.", self.refused(str(self.chosen)))
            for answer, words in ((((3, 8), True), "This is Python 3.8."), (((3, 9), False), "does not have TLS 1.3")):
                with patch.object(cross_python, "_start_once", return_value=answer):
                    self.assertIn(words, self.refused(str(self.chosen)))

    def test_every_step_of_a_link_is_looked_at(self):
        closed, open_folder = self.install / "closed", self.install / "way"
        for folder in (closed, open_folder):
            folder.mkdir()
            self.addCleanup(shutil.rmtree, folder)
        shutil.copy2(self.chosen, closed / "python3")
        (open_folder / "step").symlink_to(closed / "python3")
        (closed / "first").symlink_to("../way/step")
        with self.above():
            self.assertIsNone(cross_python._replaceable(str(closed / "first")))
            open_folder.chmod(0o1777)
            self.assertIn(f"Everybody can write to {open_folder},", cross_python._replaceable(str(closed / "first")))
            open_folder.chmod(0o755)
            (closed / "python3").chmod(0o757)
            self.assertIn(f"Everybody can write to {closed / 'python3'},", cross_python._replaceable(str(closed / "first")))

    def test_a_real_python_answers_for_itself(self):
        import ssl

        self.assertEqual((sys.version_info[:2], bool(ssl.HAS_TLSv1_3)), cross_python._start_once(sys.executable))

    def test_forget_removes_only_the_choice(self):
        self.save()
        self.assertEqual(("ok", "forgotten", 0), self.brief(self.run_python(forget=True)))
        self.assertEqual(("ok", "nothing_saved", 0), self.brief(self.run_python(forget=True)))
        self.file.symlink_to(self.chosen)
        self.assertEqual(("ok", "forgotten", 0), self.brief(self.run_python(forget=True)))
        self.assertTrue(self.chosen.exists())

    def brief(self, result):
        return result[0], result[1]["state"], result[2]

    def test_a_choice_that_the_variable_hides_says_so(self):
        os.environ["FLOATI_PYTHON"] = "/usr/bin/python3"
        with patch.object(cross_python, "check"):
            self.assertIn("unset FLOATI_PYTHON", self.run_python(str(self.chosen))[1]["copy"])
        self.assertTrue(cross_python.remedy().endswith("unset FLOATI_PYTHON"))

    def test_a_saved_python_that_somebody_else_can_now_replace_is_named(self):
        """Only `cross python` looks again. A cross-machine command does not."""
        self.save()
        why = "Another account on this computer could replace this Python: /a."
        os.environ.update(FLOATI_LAUNCHER_SOURCE="saved", FLOATI_LAUNCHER_INTERPRETER=str(self.chosen))
        with patch("ssl.HAS_TLSv1_3", True):
            for answer, expected in ((None, ("ok", 0)), (why, ("degraded", 35))):
                with self.subTest(answer), patch.object(cross_python, "_replaceable", return_value=answer) as looked:
                    TlsRuntime.current().require()
                    looked.assert_not_called()
                    status, evidence, code = self.run_python()
                    looked.assert_called_once_with(str(self.chosen))
                self.assertEqual((*expected, True), (status, code, evidence["works"]))
                self.assertEqual(answer is not None, why in evidence["copy"])
                self.assertEqual(answer is not None, "remedy" in evidence)

    def test_a_python_that_somebody_else_can_replace_is_not_saved(self):
        with patch.object(cross_python, "_replaceable", return_value="why it is refused"),\
                patch.object(cross_python, "_start_once", side_effect=AssertionError("it was started")):
            self.assertEqual("why it is refused", self.refused(str(self.chosen)))

    def test_a_choice_made_later_does_not_stop_a_running_listener(self):
        os.environ.update(FLOATI_LAUNCHER_SOURCE="system", FLOATI_LAUNCHER_INTERPRETER="/usr/bin/python3")
        self.save()
        with patch("ssl.HAS_TLSv1_3", True):
            TlsRuntime.current().require()
            os.environ["FLOATI_LAUNCHER_SOURCE"] = "unusable"
            self.chosen.unlink()
            with self.assertRaises(ProtocolRefusal) as refused:
                TlsRuntime.current().require()
        self.assertEqual("cross_runtime_unsupported", refused.exception.code)
        self.assertIn(str(self.chosen), refused.exception.detail)


ME, OTHER = 501, 502
BREW = "/opt/homebrew"
REAL = f"{BREW}/Cellar/python@3.15/3.15.0_1"
# As measured on a Mac, 2026-12-23: owner, group, mode or the link's target.
HOMEBREW = {
    "/opt": (0, 0, 0o755), BREW: (ME, 80, 0o755), f"{BREW}/opt": (ME, 80, 0o775),
    f"{BREW}/opt/python@3.15": (ME, 80, "../Cellar/python@3.15/3.15.0_1"), f"{BREW}/Cellar": (ME, 80, 0o775),
    f"{BREW}/Cellar/python@3.15": (ME, 80, 0o755), REAL: (ME, 80, 0o755), f"{REAL}/bin": (ME, 80, 0o755),
    f"{REAL}/bin/python3.15": (ME, 80, "../Python"), f"{REAL}/Python": (ME, 80, 0o755),
}


class CopyTests(unittest.TestCase):
    def test_the_copy_ledger_lists_every_sentence(self):
        source = (SOURCE / "floati/cross_python.py").read_text(encoding="utf-8")
        keys = {part.split('"')[1] for part in source.split("register(")[1:] if '"' in part[:20]}
        self.assertGreater(len(keys), 20)
        ledger = subprocess.run([sys.executable, "-B", "-c", "from floati.copy import copy_ledger_markdown as c; print(c())"],
                                cwd=SOURCE, capture_output=True, text=True, timeout=60).stdout
        self.assertEqual(set(), {key for key in keys if f"| `{key}` |" not in ledger})
        self.assertEqual((SOURCE / "docs/COPY-LEDGER.md").read_text(encoding="utf-8"), ledger[:-1])


class OwnerTests(unittest.TestCase):
    """Who could replace the saved Python. Every row of the ruling, with made-up owners and groups."""

    def why(self, path, tree, *, platform="darwin", me=ME, account_group=20):
        import stat
        from types import SimpleNamespace

        def entry(place):
            uid, gid, what = {"/": (0, 0, 0o755), **tree}[str(place)]
            kind = stat.S_IFLNK | 0o777 if isinstance(what, str) else what | (stat.S_IFREG if place == path else stat.S_IFDIR)
            return SimpleNamespace(st_uid=uid, st_gid=gid, st_mode=kind)

        with patch.object(cross_python.os, "lstat", side_effect=entry),\
                patch.object(cross_python.os, "readlink", side_effect=lambda place: tree[str(place)][2]),\
                patch.object(cross_python.os, "geteuid", return_value=me),\
                patch.object(cross_python.os, "getgid", return_value=4242),\
                patch.object(cross_python.pwd, "getpwuid", return_value=SimpleNamespace(pw_gid=account_group)),\
                patch.object(cross_python.sys, "platform", platform):
            return cross_python._replaceable(path)

    def refused_at(self, place, *arguments, **options):
        self.assertEqual(f"Another account on this computer could replace this Python: {place}. "
                         "Choose one that belongs to you or to the system.", self.why(*arguments, **options))

    def test_the_owner_is_root_or_this_user(self):
        for platform in ("darwin", "linux"):
            for uid in (0, ME):
                with self.subTest(platform=platform, uid=uid):
                    self.assertIsNone(self.why("/a/python", {"/a": (uid, 0, 0o755), "/a/python": (uid, 0, 0o755)}, platform=platform))
            for place, tree in (("/a/python", {"/a": (ME, 0, 0o755), "/a/python": (OTHER, 0, 0o755)}),
                                ("/a", {"/a": (OTHER, 0, 0o755), "/a/python": (ME, 0, 0o755)}),
                                ("/a/python", {"/a": (ME, 0, 0o755), "/a/python": (OTHER, 0, "/b"), "/b": (0, 0, 0o755)})):
                with self.subTest(platform=platform, place=place, tree=tree):
                    self.refused_at(place, "/a/python", tree, platform=platform)

    def test_a_group_that_may_write_on_a_mac_is_wheel_or_admin(self):
        for gid, fine in ((0, True), (80, True), (20, False), (601, False), (4242, False)):
            for place in ("/a", "/a/python"):
                tree = {"/a": (0, 0, 0o755), "/a/python": (0, 0, 0o755), place: (ME, gid, 0o775)}
                with self.subTest(gid=gid, place=place):
                    if fine:
                        self.assertIsNone(self.why("/a/python", tree))
                    else:
                        self.refused_at(place, "/a/python", tree)

    def test_a_group_that_may_write_on_linux_is_roots_or_the_users_own(self):
        for gid, fine in ((0, True), (1000, True), (80, False), (27, False), (4242, False)):  # 4242: this session's, by newgrp.
            tree = {"/a": (ME, gid, 0o775), "/a/python": (ME, 0, 0o755)}
            with self.subTest(gid=gid):
                if fine:
                    self.assertIsNone(self.why("/a/python", tree, platform="linux", account_group=1000))
                else:
                    self.refused_at("/a", "/a/python", tree, platform="linux", account_group=1000)

    def test_a_group_that_only_reads_is_not_asked_about(self):
        self.assertIsNone(self.why("/a/python", {"/a": (ME, 20, 0o755), "/a/python": (ME, 601, 0o750)}))

    def test_a_place_everybody_can_write_to_keeps_its_own_words(self):
        for mode in (0o777, 0o1777, 0o757):
            for gid in (0, 20):
                with self.subTest(mode=oct(mode), gid=gid):
                    self.assertEqual("Everybody can write to /a, so anybody could replace this Python. Choose one somewhere else.",
                                     self.why("/a/python", {"/a": (0, gid, mode), "/a/python": (ME, 0, 0o755)}))

    def test_homebrew_is_fine_for_the_person_who_installed_it_only(self):
        path = f"{BREW}/opt/python@3.15/bin/python3.15"
        self.assertIsNone(self.why(path, HOMEBREW))
        self.refused_at(BREW, path, HOMEBREW, me=OTHER)
        self.refused_at(f"{BREW}/Cellar", path, {**HOMEBREW, f"{BREW}/Cellar": (ME, 20, 0o775)})

    def test_the_python_org_installer_is_fine_for_everybody(self):
        base = "/Library/Frameworks/Python.framework/Versions"
        tree = {"/Library": (0, 0, 0o755), "/Library/Frameworks": (0, 0, 0o755), "/Library/Frameworks/Python.framework": (0, 0, 0o755),
                base: (0, 0, 0o775), f"{base}/3.14": (0, 80, 0o775), f"{base}/3.14/bin": (0, 80, 0o775),
                f"{base}/3.14/bin/python3.14": (0, 80, 0o775)}
        for me in (ME, OTHER):
            self.assertIsNone(self.why(f"{base}/3.14/bin/python3.14", tree, me=me))


class PersonTests(InstallCase):
    def test_only_a_person_changes_it_and_only_in_an_installed_copy(self):
        def turn(*arguments, terminal=None, folder=None):
            from contextlib import redirect_stdout
            from io import StringIO
            from floati import inbound_hold
            from floati.cli import main

            out = StringIO()
            opened = {"return_value": os.open(os.devnull, os.O_RDONLY)} if terminal else {
                "side_effect": ProtocolRefusal("inbound_hold_human_act_unavailable", "no terminal")}
            with patch.object(inbound_hold, "_terminal", **opened), redirect_stdout(out),\
                    patch.object(cross_python.Path, "cwd", return_value=folder or self.base):
                code = main(["cross", "python", *arguments])
            return code, json.loads(out.getvalue())["evidence"]

        code, evidence = turn("/usr/bin/python3", terminal=True)
        self.assertEqual((20, "cross_python_unusable"), (code, evidence["code"]))
        self.assertIn("not an installed one", evidence["detail"])
        self.save()
        seat = self.install / "seat"
        seat.mkdir()
        self.addCleanup(shutil.rmtree, seat)
        (seat / "SEAT.json").write_text("{}")
        with patch.object(cross_python, "_metadata", return_value=self.folder):
            for name, options in (("no terminal", {}), ("a seat", dict(terminal=True, folder=seat))):
                for arguments in (["--forget"], ["/usr/bin/python3"]):
                    with self.subTest(name, arguments=arguments):
                        code, evidence = turn(*arguments, **options)
                        self.assertEqual((20, "cross_human_act_unavailable"), (code, evidence["code"]))
                        self.assertTrue(self.file.exists())
            with patch.dict(os.environ, FLOATI_PYTHON="/usr/bin/python3"):
                code, evidence = turn("--forget", terminal=True)
                self.assertEqual((0, "forgotten"), (code, evidence["state"]))
                self.assertEqual("Floati forgot the Python you chose. FLOATI_PYTHON is set here, and it goes first.",
                                 evidence["copy"])
                code, evidence = turn("--forget", terminal=True)
                self.assertEqual((0, "nothing_saved"), (code, evidence["state"]))
                self.assertIn("FLOATI_PYTHON is set here, and it goes first.", evidence["copy"])


class ObserverTests(unittest.TestCase):
    """The reconciliation observer: the running Python, or the system's own. The same rule decides both."""

    def setUp(self):
        from floati import effect_reconciliation_exec as launcher

        self.launcher = launcher
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.mine = Path(temporary.name).resolve() / "python3"
        self.mine.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.mine.chmod(0o700)

    def select(self, system):
        with patch.object(self.launcher, "_system_interpreter", **system) as asked:
            return self.launcher._select_trusted_interpreter(str(self.mine)), asked

    def test_a_python_that_passes_is_used_and_nothing_else_is_asked(self):
        with patch.object(self.launcher, "_root_trusted_interpreter_path"),\
                patch.object(self.launcher, "_freeze_trusted_interpreter", return_value="running"):
            chosen, asked = self.select(dict(side_effect=AssertionError("asked the system")))
        self.assertEqual("running", chosen)

    def test_the_users_python_never_runs_it(self):
        """Both fail the rule: the refusal is the running Python's, as before."""
        for system in (dict(return_value=str(self.mine)), dict(side_effect=OSError("none"))):
            with self.subTest(system), self.assertRaises(self.launcher._InterpreterTrustFailure) as refused:
                self.select(system)
            self.assertEqual(str(self.mine), refused.exception.observation["interpreter_path"])

    def test_the_systems_answer_is_held_to_the_same_rule(self):
        true = os.path.realpath("/usr/bin/true")
        chosen, _ = self.select(dict(return_value=true))
        self.assertEqual((Path(true), 0), (chosen.path, chosen.uid))
        for answer in ("/usr/bin/python3\n/x", "python3", ""):
            with self.subTest(answer), self.assertRaises(self.launcher._InterpreterTrustFailure):
                self.select(dict(return_value=answer))

    def test_without_developer_tools_apples_path_is_not_started(self):
        ran = []

        def run(arguments, **_):
            ran.append(arguments[0])
            return subprocess.CompletedProcess(arguments, 2, b"")

        with patch.object(self.launcher.sys, "platform", "darwin"), patch.object(self.launcher.subprocess, "run", side_effect=run),\
                self.assertRaises(OSError):
            self.launcher._system_interpreter()
        self.assertEqual(["/usr/bin/xcode-select"], ran)

    def test_a_git_answer_is_the_same_under_the_systems_python(self):
        """A real repository: the commit it saw, and a commit that is not there."""
        from tests.test_effect_reconciliation_exec import EffectReconciliationExecTests as Requests

        try:
            system = self.launcher._freeze_trusted_interpreter(self.launcher._system_interpreter())
        except OSError:
            self.assertRaises(self.launcher._InterpreterTrustFailure, self.launcher._select_trusted_interpreter, str(self.mine))
            return
        requests = Requests("test_exec_trusts_only_frozen_root_owned_canonical_interpreter")
        requests.base = self.mine.parent
        repository, head = requests.make_repository()
        with patch.object(self.launcher.sys, "executable", str(self.mine)), patch.object(self.launcher, "_TRUSTED_INTERPRETER", None):
            same = self.launcher.observe_effect_reconciliation(requests.request_remote(repository, head))
            other = self.launcher.observe_effect_reconciliation(requests.request_remote(repository, "0" * len(head)))
            self.assertEqual(system.path, self.launcher._TRUSTED_INTERPRETER.path)
        self.assertEqual(("reconciliation_inconclusive", head), (same.reason_code, same.observation["observed_ref_digest"]))
        self.assertEqual(("failed", "ref_digest_mismatch"), (other.outcome, other.reason_code))


if __name__ == "__main__":
    unittest.main()
