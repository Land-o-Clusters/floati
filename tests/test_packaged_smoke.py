"""F10-1 gate two — PACKAGED-TREE SMOKE BATTERY over the manifest's own tree.

Ruling (`docs/design/f10-1-remedy-ruling-2026-08-30.md`): an isolated
install tree, **one real command per verb family past `--help`** —
because **A LAZY IMPORT MOVES A PACKAGING DEFECT FROM STARTUP TO FIRST
REAL USE**, and help proves nothing. The tree is built from the
bundle manifest's file list — the release's own vouched set — and the
battery asserts the dark locks package is ABSENT from it before running,
so the tree stands exactly as a real installation would.

Every command runs with cwd at the isolated tree and the tree's own
`scripts/floati` launcher, against a scratch fleet root, and must return
a parsed artifact with the expected status — a crash, an unparseable
stdout, or a wrong exit fails the battery.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from floati import __version__
from floati.wiring_journal import journal_path
from scripts.fixture_finalizer import owned_child
from tests.doctor_prerequisite import doctor_prerequisite
from tests.temp_roots import REAL_TEMP_ROOT
from tests.time_bounds import derived_watch_liveness_bound_seconds

REPOSITORY_ROOT = Path(__file__).parents[1]
LAUNCHER = "scripts/floati"


def _readme_install(
    arguments: list[str], *, source: Path, environment: dict,
    destination: Path, managed_files: int,
) -> subprocess.CompletedProcess:
    """Bound a stalled first install using its observed journal progress."""
    # The initial window measures CLI startup, as the watch test does.
    # After startup the relevant cost is the install's own journal cadence.
    startup_budget = derived_watch_liveness_bound_seconds()
    budget = startup_budget
    journal = journal_path(destination)
    # One manifest-before-meaning entry per managed file, then metadata.
    entry_limit = managed_files + 1
    previous_entries = 0
    started = time.monotonic()
    start_load = os.getloadavg()
    with owned_child(
        arguments, cwd=source, env=environment, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as process:
        window_started = started
        while True:
            try:
                stdout, stderr = process.communicate(timeout=budget)
                return subprocess.CompletedProcess(
                    arguments, process.returncode, stdout, stderr,
                )
            except subprocess.TimeoutExpired as error:
                try:
                    entries = journal.read_bytes().count(b"\n")
                except FileNotFoundError:
                    entries = 0
                now = time.monotonic()
                if not previous_entries < entries <= entry_limit:
                    process.kill()
                    process.communicate()
                    raise AssertionError(
                        f"README install watchdog expired with {entries}/{entry_limit} "
                        f"journal entries (previous sample {previous_entries}). "
                        f"Window={budget:.2f}s, elapsed={now - started:.2f}s, "
                        f"loadavg at start={start_load}, at timeout={os.getloadavg()}"
                    ) from error
                seconds_per_entry = (now - window_started) / (entries - previous_entries)
                # Give the next entry room for slower journal scans and disk
                # commits. Bound each stall window even when the sample is sparse.
                budget = min(4 * startup_budget, max(startup_budget, 16 * seconds_per_entry))
                previous_entries = entries
                window_started = now


class PackagedSmokeBattery(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        cls.tree = Path(cls.temp.name) / "tree"
        cls.tree.mkdir()
        manifest = json.loads(
            (REPOSITORY_ROOT / "bundle-manifest.v0.json").read_text(
                encoding="utf-8"))
        for entry in manifest["files"]:
            destination = cls.tree / entry["path"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPOSITORY_ROOT / entry["path"], destination)
            destination.chmod(0o755 if entry["path"].startswith("scripts/")
                              else 0o644)
        # the precondition the battery exists to exercise: the dark
        # package the two live modules used to import is NOT in the tree
        cls.assertFalse(
            cls,
            (cls.tree / "floati" / "locks" / "cleanup.py").exists(),
            "the packaged tree carries the dark locks package")
        cls.fleet = Path(cls.temp.name) / "fleet"
        cls.solo = Path(cls.temp.name) / "solo"
        # SEND-SHA-RESOLVES-1: every command runs with cwd at the tree, so
        # the tree is made the servable checkout of the sha the bus-family
        # send carries — a real installation lives inside a checkout.
        def tree_git(*arguments: str) -> str:
            completed = subprocess.run(
                ["/usr/bin/git", *arguments], cwd=str(cls.tree), check=True,
                capture_output=True, text=True,
                env=dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null"))
            return completed.stdout.strip()
        tree_git("init", "--quiet", "--initial-branch=main")
        tree_git("config", "user.name", "Packaged Smoke")
        tree_git("config", "user.email", "packaged-smoke@example.invalid")
        tree_git("add", ".")
        tree_git("commit", "--quiet", "-m", "packaged tree")
        cls.send_sha = tree_git("rev-parse", "HEAD")
        tree_git("update-ref", "refs/remotes/origin/main", cls.send_sha)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.temp.cleanup()

    def floati(self, *arguments: str, expect_ok: bool = True) -> dict:
        completed = subprocess.run(
            [str(self.tree / LAUNCHER), *arguments],
            cwd=str(self.tree),
            capture_output=True,
            text=True,
            timeout=120,
        )
        artifact = None
        for stream in (completed.stdout, completed.stderr):
            try:
                artifact = json.loads(stream)
                break
            except json.JSONDecodeError:
                continue
        if expect_ok:
            # THE load-bearing assertion: a real use of the verb produces
            # a parsed artifact with ok status. A lazy-import crash emits
            # no artifact at all. A completed command must agree with its
            # successful artifact, including status with an advisory finding.
            self.assertIsNotNone(
                artifact,
                f"rc={completed.returncode} no artifact; "
                f"stderr={completed.stderr[-400:]}")
            self.assertEqual("ok", artifact["status"], artifact)
            self.assertEqual(0, completed.returncode, artifact)
        return artifact

    def test_real_commands_per_verb_family(self) -> None:
        # bootstrap + node families
        self.floati("init", "--root", str(self.fleet))
        self.floati(
            "register", "--root", str(self.fleet), "smoke-a",
            "--harness", "codex")
        self.floati(
            "register", "--root", str(self.fleet), "smoke-b",
            "--harness", "codex")
        # bus family: send, inbox, ack round-trip
        self.floati(
            "send", "--root", str(self.fleet), "--from", "smoke-a",
            "--to", "smoke-b", "--repo", "smoke", "--sha", self.send_sha,
            "--doc", "docs/design/f10-1-remedy-ruling-2026-08-30.md",
            "--note", "packaged smoke battery")
        inbox = self.floati(
            "inbox", "--root", str(self.fleet), "--as", "smoke-b", "--peek")
        messages = inbox["evidence"]["messages"]
        self.assertEqual(1, len(messages), "smoke-b inbox is empty")
        self.floati(
            "ack", "--root", str(self.fleet), "--as", "smoke-b",
            "--session", "smoke-b-session", "--id", messages[0]["id"])
        # truth surfaces (render-family verbs take --json: exit 22 is the
        # contract's own "re-run with --json" remedy)
        self.floati("status", "--root", str(self.fleet), "--json")
        self.floati("log", "--root", str(self.fleet))
        self.floati("describe", "--json")
        self.floati("graph", "--root", str(self.fleet), "--json")
        self.floati("receipts", "smoke-b", "--root", str(self.fleet))
        # health family
        # --source is currency-comparison data (a real checkout); the
        # imports still come from the isolated tree via the launcher.
        # Doctor may lawfully report degraded on a scratch root or cannot_speak
        # when no installer destination was named; the artifact must parse.
        artifact = self.floati(
            "doctor", "--root", str(self.fleet), "--source",
            str(REPOSITORY_ROOT), expect_ok=False)
        self.assertIn(artifact["status"], ("ok", "degraded", "cannot_speak"))
        # solo work family
        self.floati("init", "--root", str(self.solo), "--solo", "solo-a",
                    "--harness", "codex")
        # wake family: a real status run (typed states allowed)
        artifact = self.floati(
            "wake", "status", "--root", str(self.fleet), "--as", "smoke-b",
            "--session", "smoke-b-session", expect_ok=False)
        self.assertIn(artifact["status"],
                      ("ok", "refused", "intentional_silence", "no_result"))
        if artifact["status"] == "refused":
            self.assertTrue(
                artifact["evidence"].get("code"),
                "a typed refusal must name its code")

    def test_readme_first_run_path_is_clean(self) -> None:
        self._assert_readme_first_run_path_is_clean()

    def _assert_readme_first_run_path_is_clean(self) -> None:
        """REL-1: the printed commands work from one fresh local clone."""

        python = Path("/usr/bin/python3")
        git = Path("/usr/bin/git")
        release_ref = f"v{__version__}"
        for tool in (python, git):
            if not tool.is_file():
                self.fail(json.dumps({
                    "status": "typed_absence",
                    "tool": str(tool),
                }, sort_keys=True))

        seed = Path(self.temp.name) / "readme-seed"
        seed.mkdir()
        manifest = json.loads(
            (REPOSITORY_ROOT / "bundle-manifest.v0.json").read_text(encoding="utf-8")
        )
        for entry in manifest["files"]:
            target = seed / entry["path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPOSITORY_ROOT / entry["path"], target)
            target.chmod(0o755 if entry["path"].startswith("scripts/") else 0o644)
        shutil.copyfile(
            REPOSITORY_ROOT / "bundle-manifest.v0.json",
            seed / "bundle-manifest.v0.json",
        )
        shutil.copyfile(REPOSITORY_ROOT / "README.md", seed / "README.md")

        def run_git(cwd: Path, *arguments: str) -> None:
            completed = subprocess.run(
                [str(git), *arguments], cwd=str(cwd), capture_output=True,
                text=True, check=False, timeout=120,
            )
            self.assertEqual(0, completed.returncode, completed.stderr)

        run_git(seed, "init", "--quiet", "--initial-branch=main")
        run_git(seed, "config", "user.name", "Release Acceptance")
        run_git(seed, "config", "user.email", "release@example.invalid")
        run_git(seed, "add", ".")
        run_git(seed, "commit", "--quiet", "-m", "release fixture")
        run_git(seed, "tag", release_ref)
        source = Path(self.temp.name) / "readme-clone"
        run_git(Path(self.temp.name), "clone", "--quiet", "--no-local", str(seed), str(source))

        destination = Path(self.temp.name) / "readme-install"
        fleet = Path(self.temp.name) / "readme-sessions"
        clean_home = Path(self.temp.name) / "readme-home"
        clean_home.mkdir()
        readme = (source / "README.md").read_text(encoding="utf-8")
        self.assertIn(
            f"git -C /absolute/floati checkout {release_ref}\n"
            "cd /absolute/floati\n"
            f"python3 -B -m floati install --source /absolute/floati --destination /absolute/install --ref {release_ref}",
            readme,
        )
        self.assertIn(
            "floati init --root /absolute/my-sessions --solo me --harness Codex",
            readme,
        )
        self.assertIn(
            "floati doctor --root /absolute/my-sessions --source /absolute/floati --destination /absolute/install",
            readme,
        )

        environment = {
            **os.environ,
            "HOME": str(clean_home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        if Path("/Library/Developer/CommandLineTools/usr/bin/python3").is_file():
            environment["DEVELOPER_DIR"] = "/Library/Developer/CommandLineTools"

        def read_artifact(completed: subprocess.CompletedProcess) -> tuple[int, dict]:
            stream = completed.stdout or completed.stderr
            try:
                artifact = json.loads(stream)
            except json.JSONDecodeError:
                self.fail(
                    f"rc={completed.returncode} produced no JSON artifact; "
                    f"stderr={completed.stderr[-400:]}"
                )
            return completed.returncode, artifact

        def run_artifact(step: str, arguments: list[str], cwd: Path) -> tuple[int, dict]:
            started = time.monotonic()
            start_load = os.getloadavg()
            try:
                completed = subprocess.run(
                    arguments, cwd=str(cwd), env=environment, capture_output=True,
                    text=True, check=False, timeout=120,
                )
            except subprocess.TimeoutExpired:
                self.fail(
                    f"README {step} timed out: bound=120s, "
                    f"elapsed={time.monotonic() - started:.2f}s, "
                    f"loadavg at start={start_load}, at timeout={os.getloadavg()}"
                )
            return read_artifact(completed)

        run_git(source, "checkout", "--quiet", release_ref)
        install_rc, install = read_artifact(_readme_install([
            str(python), "-B", "-m", "floati", "install", "--source", str(source),
            "--destination", str(destination), "--ref", release_ref,
        ], source=source, environment=environment, destination=destination,
            managed_files=len(manifest["files"])))
        self.assertEqual(0, install_rc, install)
        self.assertEqual("ok", install["status"], install)
        environment["PATH"] = os.pathsep.join((
            str(destination / "scripts"), "/usr/bin", "/bin", "/usr/sbin", "/sbin",
        ))
        command = str(destination / "scripts" / "floati")
        init_rc, initialized = run_artifact("init", [
            command, "init", "--root", str(fleet), "--solo", "me", "--harness", "Codex",
        ], source)
        self.assertEqual(0, init_rc, initialized)
        self.assertEqual("ok", initialized["status"], initialized)
        doctor_rc, doctor = run_artifact("doctor", [
            command, "doctor", "--root", str(fleet), "--source", str(source),
            "--destination", str(destination),
        ], source)
        self.assertEqual(0, doctor_rc, (doctor_prerequisite(doctor), doctor))
        self.assertEqual("healthy", doctor["status"], doctor)
        unresolved = [
            row for row in doctor["evidence"]["findings"]
            if row["severity"] not in {"ok", "info"}
        ]
        self.assertEqual([], unresolved, doctor)


if __name__ == "__main__":
    unittest.main()
