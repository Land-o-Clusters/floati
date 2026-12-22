"""Opt-in package qualification. Install the build job's tools in a scratch venv.

Building the distributions and staging backend wheels need an index.
Both Floati installs must work with the index disabled.
"""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from build import ProjectBuilder


ROOT = Path(__file__).resolve().parents[1]


class PackageMetadataTests(unittest.TestCase):
    def test_strict_check_and_offline_installs(self):
        with tempfile.TemporaryDirectory() as scratch:
            bank = Path(scratch).resolve()
            dist = bank / "dist"

            def run(*args):
                subprocess.run(args, cwd=bank, check=True, timeout=300)

            # The release check builds both files, checks both with Twine,
            # and exercises the wheel in its own offline environment.
            run(sys.executable, "-B", ROOT / "scripts/check-pypi-package.py",
                "--output-dir", dist)
            sdist, = dist.glob("*.tar.gz")
            wheels = bank / "backend"
            run(sys.executable, "-m", "pip", "download", "--only-binary=:all:",
                "--dest", wheels, *sorted(ProjectBuilder(ROOT).build_system_requires))
            run(sys.executable, "-m", "venv", bank / "source")
            bin_dir = bank / "source/bin"
            run(bin_dir / "python", "-m", "pip", "install", "--no-cache-dir",
                "--no-index", "--find-links", wheels, "--no-deps", sdist)
            self.assertEqual(
                sdist.name[len("floati-"):-len(".tar.gz")],
                subprocess.check_output([bin_dir / "floati", "--version"], cwd=bank,
                                        text=True, timeout=20).strip(),
            )


if __name__ == "__main__":
    unittest.main()
