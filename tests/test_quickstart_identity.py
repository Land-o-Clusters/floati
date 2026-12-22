"""Replay the wheel check's handoff with the source launcher."""
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

from tests.temp_roots import REAL_TEMP_ROOT


class QuickstartIdentityTests(unittest.TestCase):
    def test_readme_sessions_match_arm_and_inbox_receipts(self):
        self.replay()

    def replay(self, readme=None):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        handoff = runpy.run_path(str(scripts / "check-pypi-package.py"))["check_handoff"]
        with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as scratch:
            env = {"HOME": scratch, "PATH": "/usr/bin:/bin", "TMPDIR": scratch,
                   "PYTHONDONTWRITEBYTECODE": "1"}
            root = scripts.parent
            if readme is not None:
                root = Path(scratch)
                (root / "README.md").write_text(readme, encoding="utf-8")
            with patch.dict(handoff.__globals__, ROOT=root):
                handoff(scripts / "floati", Path(scratch), env, packaged=False)

    def with_demo_exit(self):
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        before, heading, _ = readme.partition("### Install from a source checkout")
        self.assertTrue(heading)
        exit_block = '```sh\nfloati setup --root "$HOME/floati-demo" --unwire\n```\n'
        if exit_block not in before:
            before += exit_block + "\n"
        return before + heading

    def test_demo_exit_preserves_the_identity_replay(self):
        self.replay(self.with_demo_exit())

    def test_demo_exit_cannot_replace_or_hide_a_setup_step(self):
        readme = self.with_demo_exit()
        preview, confirm = [line for line in readme.splitlines(keepends=True)
                            if line.startswith("floati setup ") and "--seat codex" in line]
        for step in (preview, confirm):
            for copies in (0, 2):
                with self.subTest(step=step, copies=copies), self.assertRaises(ValueError):
                    self.replay(readme.replace(step, step * copies, 1))
        with self.assertRaises(ValueError):
            self.replay(readme.replace(confirm, preview, 1))
        with self.assertRaises(ValueError):
            self.replay(readme.replace(preview, confirm, 1))

    def test_demo_exit_does_not_mask_wrong_thread_ids(self):
        readme = self.with_demo_exit()
        for step, split in (("arm", readme.partition), ("inbox", readme.rpartition)):
            before, flag, after = split('--session "$CODEX_THREAD_ID"')
            self.assertTrue(flag)
            with self.subTest(step=step), self.assertRaisesRegex(AssertionError, "acting_session_id"):
                self.replay(before + "--session demo-codex" + after)
