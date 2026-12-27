"""Doctor on the demo of a new person: healthy while only their own choices are open, loud when something broke."""
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from floati.codex_hook_trust import observe_codex_waiter_hooks
from floati.doctor_package import installed_doctor
from floati.tui_doctor import render_doctor
from tests.test_setup_screen import SetupCase


class FreshDemoDoctorTests(SetupCase):
    def setUp(self):
        super().setUp()
        preview = self.record(*self.codex())
        self.record(*self.codex(), "--confirm", preview["confirmation"])
        self.run_words(["register", "--root", str(self.root), "claude", "--harness", "Claude"], __import__("io").StringIO())
        package = patch("floati.doctor_package._check_distribution", return_value={"version": "x", "entry_point": "y"})
        package.start()
        self.addCleanup(package.stop)

    def doctor(self):
        report, code = installed_doctor(str(self.root))
        rows = {row["code"]: row["severity"] for row in report["findings"] if row["severity"] in ("warning", "error")}
        return code, report["state"], rows, render_doctor(report)

    def config(self, **state):
        row, = observe_codex_waiter_hooks(self.hooks)
        lines = ["[hooks.state." + json.dumps(row["hook_trust_key"]) + "]"]
        lines += [f"{key} = {json.dumps(value)}" for key, value in state.items()]
        self.hooks.with_name("config.toml").write_text("\n".join(lines) + "\n")
        return row

    def test_a_correct_demo_is_healthy_and_names_what_is_left_to_the_person(self):
        code, state, broken, text = self.doctor()
        self.assertEqual((0, "healthy", {}), (code, state, broken), text)
        last = text.rpartition("Nothing is broken. You can still do this:\n")[2]
        self.assertIn("trust `floati-codex", last)
        self.assertIn("floati hook install --help", last)
        self.assertEqual(2, len(last.splitlines()), last)

    def test_an_account_without_codex_hooks_is_healthy(self):
        self.hooks.unlink()
        code, state, broken, text = self.doctor()
        self.assertEqual((0, "healthy", {}), (code, state, broken), text)
        self.assertNotIn("trust `floati-codex", text)

    def test_the_report_still_says_that_the_hook_is_not_armed(self):
        report, _code = installed_doctor(str(self.root))
        row, = [row for row in report["findings"] if row["code"] == "codex_wait_hook_trust"]
        self.assertIs(False, row["hook_armed"])
        self.assertEqual("untrusted_pending_user", row["hook_trust"])

    def test_a_trusted_hook_leaves_only_the_claude_step(self):
        self.config(trusted_hash=observe_codex_waiter_hooks(self.hooks)[0]["hook_trust_current_hash"])
        code, state, broken, text = self.doctor()
        self.assertEqual((0, "healthy", {}), (code, state, broken), text)
        self.assertNotIn("trust `floati-codex", text)

    def test_what_is_broken_stays_a_warning_and_exit_35(self):
        launcher = self.waiter / "current"
        target = os.readlink(launcher)
        text = self.hooks.read_text()
        wait_map = self.root / "codex-wait"

        def gone():
            launcher.unlink()

        def no_fleet():
            self.hooks.write_text(text.replace("--root ", "--root /gone", 1).replace("/gone'", "'/gone"))

        def unsupported():
            self.hooks.write_text(text.replace("--for fresh-work", "--for other-work"))

        def extra_folder():
            (self.root / "leftover").mkdir()
            (self.root / "leftover/file").write_text("x")

        faults = {
            "changed after trust": lambda: self.config(trusted_hash="0" * 64),
            "switched off": lambda: self.config(enabled=False),
            "program gone": gone, "fleet gone": no_fleet, "command changed": unsupported,
            "unknown files in the fleet": extra_folder,
            "hooks unreadable": lambda: self.hooks.write_text("{"),
            "registry damaged": lambda: (self.root / "registry/entries.jsonl").write_text("{\n"),
        }
        registry = (self.root / "registry/entries.jsonl").read_bytes()
        for name, plant in faults.items():
            with self.subTest(fault=name):
                plant()
                code, state, broken, shown = self.doctor()
                self.assertEqual((35, "degraded"), (code, state), shown)
                self.assertTrue(broken, shown)
                self.assertNotIn("Nothing is broken", shown)
            self.hooks.write_text(text)
            self.hooks.with_name("config.toml").unlink(missing_ok=True)
            if not launcher.is_symlink():
                launcher.symlink_to(target)
            shutil.rmtree(self.root / "leftover", ignore_errors=True)
            (self.root / "registry/entries.jsonl").write_bytes(registry)
        self.assertEqual(0, self.doctor()[0])


if __name__ == "__main__":
    import unittest

    unittest.main()
