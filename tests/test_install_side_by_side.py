"""Install and uninstall beside a Floati that a package tool installed: each refusal names the command that solves it."""
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from floati.cli import main
from floati.deploy import _make_destination
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT

ROOT = Path(__file__).resolve().parents[1]


class SideBySideTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()

    def package(self, marker):
        """The two paths that uv and pipx leave: a program in its own environment, and a link to it on PATH."""
        environment = self.home / "tools" / marker.partition(".")[0] / "floati"
        (environment / "bin").mkdir(parents=True)
        (environment / "bin/floati").write_text("#!/bin/sh\n")
        (environment / "bin/floati").chmod(0o755)
        (environment / marker).write_text("")
        folder = self.home / "on-path" / marker
        folder.mkdir(parents=True)
        (folder / "floati").symlink_to(environment / "bin/floati")
        return folder

    def floati(self, *words, path="/usr/bin:/bin"):
        result = subprocess.run([sys.executable, "-B", "-m", "floati", *words], cwd=ROOT, capture_output=True,
                                text=True, timeout=120, env={"HOME": str(self.home), "PATH": path})
        self.assertNotIn("Traceback", result.stderr)
        return result.returncode, json.loads(result.stdout)["evidence"]

    def install(self, destination, **options):
        return self.floati("install", "--source", str(ROOT), "--destination", str(destination), "--ref", "HEAD", **options)

    def test_source_install_beside_a_package_names_the_tool_that_removes_it(self):
        for marker, command in (("uv-receipt.toml", "uv tool uninstall floati"),
                                ("pipx_metadata.json", "pipx uninstall floati")):
            with self.subTest(marker=marker):
                folder = self.package(marker)
                code, evidence = self.install(self.home / "copy", path=f"{folder}:/usr/bin:/bin")
                self.assertEqual((20, "deployment_shadow_found"), (code, evidence["code"]), evidence)
                self.assertTrue(evidence["remedy"].endswith(": " + command), evidence)
                self.assertFalse((self.home / "copy").exists())

    def test_uninstall_of_a_package_names_the_tool_that_removes_it(self):
        folder = self.package("uv-receipt.toml")
        for destination in (folder, folder.parent.parent / "tools/uv-receipt/floati"):
            with self.subTest(destination=destination):
                code, evidence = self.floati("uninstall", "--destination", str(destination))
                self.assertEqual((20, "uninstall_manifest_missing"), (code, evidence["code"]), evidence)
                self.assertTrue(evidence["remedy"].endswith(": uv tool uninstall floati"), evidence)
        code, evidence = self.floati("uninstall", "--destination", str(self.home))
        self.assertEqual("uninstall_manifest_missing", evidence["code"])
        self.assertNotIn("uv tool", evidence["remedy"])

    def test_plain_uninstall_from_a_package_names_the_tool(self):
        self.package("uv-receipt.toml")
        for prefix, expected in ((self.home / "tools/uv-receipt/floati", True), (self.home, False)):
            output = io.StringIO()
            with patch.object(sys, "prefix", str(prefix)), redirect_stdout(output):
                self.assertEqual(20, main(["uninstall"]))
            evidence = json.loads(output.getvalue())["evidence"]
            self.assertEqual("arguments_invalid", evidence["code"])
            self.assertEqual(expected, str(evidence["remedy"]).endswith(": uv tool uninstall floati"), evidence)

    def test_missing_folders_above_the_destination_are_made(self):
        destination = self.home / "one/two/floati"
        previous = os.umask(0o002)
        try:
            _make_destination(destination)
        finally:
            os.umask(previous)
        self.assertEqual([0o755, 0o755, 0o700], [stat.S_IMODE(folder.stat().st_mode)
                         for folder in (self.home / "one", self.home / "one/two", destination)])

    def test_a_folder_that_cannot_be_made_is_a_refusal_with_the_command(self):
        locked = self.home / "in the way"
        locked.write_text("a file, so that nobody can make a folder below it")
        with self.assertRaises(ProtocolRefusal) as refused:
            _make_destination(locked / "one/floati")
        self.assertEqual("deployment_destination_invalid", refused.exception.code)
        command = shlex.split(refused.exception.remedy.rpartition(": ")[2])
        self.assertEqual(["mkdir", "-p", str(locked / "one")], command)
        locked.unlink()
        subprocess.run(command, check=True)
        _make_destination(locked / "one/floati")


if __name__ == "__main__":
    unittest.main()
