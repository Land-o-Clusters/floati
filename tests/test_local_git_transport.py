"""Local observations must not turn partial-clone reads into fetches."""
import ast
import shlex
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

from floati import cli, doctor, seat_onboarding, update_apply, verification
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_fl2_git_maintenance import ROOT, _bindings, _coordinates, _same_expression


class GitEnvironmentCensusTests(unittest.TestCase):
    def test_every_git_launch_has_a_local_environment(self):
        from floati import effect_reconciliation_observer as observer
        from floati import git_process, scrub, worktree_safety

        expected = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}
        self.assertEqual(expected, git_process.LOCAL_GIT_ENV)
        self.assertEqual(dict(expected, GIT_ALLOW_PROTOCOL="file"), git_process.FILE_CLONE_ENV)
        for environment in (git_process.fixed_git_environment("/usr/bin/git"),
                            scrub._git_environment(), observer._git_environment(remote=False),
                            worktree_safety._SANDBOX_ENV):
            self.assertLessEqual(expected.items(), environment.items())
        self.assertNotIn("GIT_ALLOW_PROTOCOL", observer._git_environment(remote=True))
        # Include source-only owners, even when omitted from the installed bundle.
        for path in (ROOT / "floati").rglob("*.py"):
            name = path.relative_to(ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            sites = _coordinates(name, source)
            if sites:
                tree = ast.parse(source)
                for owner, line, _ in sites:
                    with self.subTest(path=name, owner=owner, line=line):
                        self.check_launch(name, tree, owner, line)

    def check_launch(self, path, tree, owner, line):
        if owner == "_BORROWED_GIT_PRELUDE.<module>":
            # _coordinates also verifies both forwarders and execve's os.environ.
            from floati.adhoc_workspace import _borrowed_git_launch
            _, env = _borrowed_git_launch(3, {"dev": 1, "ino": 2}, ("status",))
            self.assertEqual(("", "1"), (env["GIT_ALLOW_PROTOCOL"], env["GIT_NO_LAZY_FETCH"]))
            return
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and n.lineno == line]
        envs = [kw.value for call in calls for kw in call.keywords if kw.arg == "env"]
        self.assertEqual(1, len(envs), "Git requires an explicit transport policy")
        env = envs[0]
        if path == "floati/effect_reconciliation_observer.py" and owner == "_run_git":
            self.assertTrue(_same_expression(env, "environment"))
            remote = []
            for call in ast.walk(tree):
                if isinstance(call, ast.Call) and _same_expression(call.func, "_run_git"):
                    if _same_expression(call.args[1], "_git_environment(remote=True)"):
                        remote.append(ast.literal_eval(call.args[0].elts[1]))
                    else:
                        self.assertTrue(_same_expression(call.args[1], "_git_environment(remote=False)"))
            self.assertEqual(["ls-remote"], remote)
            return
        if path == "floati/locks/git_observer.py":
            self.assertTrue(_same_expression(env, "self._environment()"))
            method = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                          and n.name == "_environment")
            self.assertIn("LOCAL_GIT_ENV", {n.id for n in ast.walk(method) if isinstance(n, ast.Name)})
            return
        if path == "floati/scrub.py":
            self.assertTrue(_same_expression(env, "_git_environment()"))
            return
        if path == "floati/seat_teardown_activity.py":
            self.assertTrue(_same_expression(env, "env or fixed_git_environment('/usr/bin/git')"))
            return
        if isinstance(env, ast.Name):
            scopes = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                      and n.lineno <= line <= n.end_lineno]
            scope = max(scopes, key=lambda n: n.lineno)
            for update in ast.walk(scope):
                if (isinstance(update, ast.Call) and update.lineno < line
                        and _same_expression(update.func, env.id + ".update")
                        and any(isinstance(n, ast.Name) and n.id == "LOCAL_GIT_ENV"
                                for n in ast.walk(update))):
                    return
            # The manifest and release helpers receive their prepared environment
            # from the inventory and release entry points respectively.
            if owner in ("_read_git_inventory", "_write_tag_snapshot.git"):
                self.assertEqual("environment", env.id)
                scope = tree
            bindings = _bindings(ast.walk(scope))
            env = bindings.get(env.id, _bindings(tree.body).get(env.id))
            self.assertIsNotNone(env)
        names = {n.id for n in ast.walk(env) if isinstance(n, ast.Name)}
        self.assertTrue(names & {"LOCAL_GIT_ENV", "fixed_git_environment"},
                        "Git launch lacks local transport restrictions")

    def test_planted_inherited_git_is_rejected(self):
        source = "import subprocess\ndef added():\n    subprocess.run(['git', 'status'])\n"
        path = "floati/new_caller.py"
        (owner, line, _), = _coordinates(path, source)
        with self.assertRaisesRegex(AssertionError, "explicit transport policy"):
            self.check_launch(path, ast.parse(source), owner, line)


class LocalTransportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.origin = self.base / "origin"
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "--initial-branch=main")
        self.git(self.origin, "config", "uploadpack.allowFilter", "true")
        (self.origin / "file").write_text("not cloned\n")
        self.git(self.origin, "add", "file")
        self.git(self.origin, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "fixture")

    @staticmethod
    def git(repo, *args, check=True):
        return subprocess.run(["/usr/bin/git", "-C", str(repo), *args],
                              env={"PATH": "/usr/bin:/bin", "HOME": "/var/empty",
                                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
                              check=check, capture_output=True, text=True, timeout=10)

    def test_partial_clone_reads_never_contact_the_promisor(self):
        repo = self.base / "partial"
        self.git(self.base, "clone", "--filter=blob:none", "--no-checkout",
                 self.origin.as_uri(), str(repo))
        marker = self.base / "contact"
        helper = self.base / "upload"
        helper.write_text("#!/bin/sh\necho contact >> " + shlex.quote(str(marker)) + "\nexit 1\n")
        helper.chmod(0o700)
        self.git(repo, "config", "remote.origin.uploadpack", str(helper))
        sha = self.git(self.origin, "rev-parse", "HEAD:file").stdout.strip()
        verifier = object.__new__(verification.DeliveryVerifier)
        for name, read in (
            ("send", lambda: cli._require_banked_sha(sha, repository=str(repo))),
            ("verify", lambda: verifier._require_banked(repo, sha, time.monotonic() + 10)),
            ("doctor", lambda: doctor._git(repo, "cat-file", "-e", sha)),
        ):
            with self.subTest(name=name):
                marker.unlink(missing_ok=True)
                with self.assertRaises((ProtocolRefusal, verification._Unrunnable)) as caught:
                    read()
                self.assertFalse(marker.exists(), name)
                if name in ("send", "verify"):
                    self.assertIn("git fetch", str(caught.exception.remedy))
        # Positive control with a real missing blob. A quiet recording remote
        # is meaningful only if an ordinary unfenced lookup reaches it.
        marker.unlink(missing_ok=True)
        self.git(repo, "cat-file", "-e", sha, check=False)
        self.assertTrue(marker.is_file())

    def test_both_local_clone_paths_accept_files_and_refuse_other_transports(self):
        bundle = self.base / "fixture.bundle"
        self.git(self.origin, "bundle", "create", str(bundle), "--all")
        seat = self.base / "seat"
        seat_onboarding._git(self.base, "clone", "--no-hardlinks", "--", str(self.origin), str(seat))
        self.assertTrue((seat / "file").is_file())
        result = update_apply._git("/usr/bin/git", ("clone", "--no-checkout", str(bundle),
                                   str(self.base / "update")), cwd=self.base)
        self.assertEqual(0, result.returncode, result.stderr)
        for protocol in ("ssh", "https"):
            url = protocol + "://127.0.0.1:1/fixture"
            with self.subTest(protocol=protocol):
                with self.assertRaises(ProtocolRefusal) as caught:
                    seat_onboarding._git(self.base, "clone", "--", url, str(self.base / "remote"))
                self.assertIn("not allowed", str(caught.exception))
                result = update_apply._git("/usr/bin/git", ("clone", url, str(self.base / "remote")),
                                           cwd=self.base)
                self.assertNotEqual(0, result.returncode)
                self.assertIn("not allowed", result.stderr)
