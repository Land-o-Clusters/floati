"""Commands Floati prints are run here exactly as printed, in folders whose names have spaces."""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from floati.cli import main
from floati.errors import ProtocolRefusal
from floati.registry import Registry
from floati.root import FloatiRoot
from tests.temp_roots import REAL_TEMP_ROOT
from tests.waiter_timing import scripted_readiness


def run_printed(command: str, **filled: str) -> tuple[int, dict]:
    """Let the shell's own word rules split the line; ``filled`` replaces its placeholders."""
    words = shlex.split(command)
    if Path(words[0]).name != "floati":
        raise AssertionError("not a floati command: " + command)
    for placeholder, value in filled.items():
        words = [word.replace(placeholder, value) for word in words]
    output = io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
        try:
            code = main(words[1:])
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, json.loads(output.getvalue())


class PrintedCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name) / "my work"
        self.base.mkdir()
        home = self.base / "home"
        home.mkdir()
        environment = mock.patch.dict(os.environ, {"HOME": str(home)})
        environment.start()
        self.addCleanup(environment.stop)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        for node, harness in (("lead", "architect"), ("seat", "Cursor")):
            Registry(self.root).register(node, harness)
        self.workspace = self.base / "seat folder"
        self.workspace.mkdir()

    def assert_ok(self, command: str, **filled: str) -> dict:
        code, artifact = run_printed(command, **filled)
        self.assertEqual((0, "ok"), (code, artifact["status"]), (command, artifact))
        return artifact["evidence"]

    def test_the_seat_migration_doctor_prints_runs_as_printed(self) -> None:
        from floati.seat_migration import remedy_for

        self.assert_ok("floati waiter arm --node seat --harness cursor --hook-timeout-seconds 1800 "
            f"--wait-deadline-seconds 1500 --root {shlex.quote(str(self.root.path))} "
            f"--workspace {shlex.quote(str(self.workspace))}")
        self.assert_ok(remedy_for(self.root, "seat", self.workspace))
        self.assertTrue((self.workspace / "SEAT.json").is_file())

    def test_the_architect_role_a_refused_grant_asks_for_runs_as_printed(self) -> None:
        from floati.grants import AuthorityGrantService

        with self.assertRaises(ProtocolRefusal) as refused:
            AuthorityGrantService(self.root)._require_architect("lead")
        self.assert_ok(refused.exception.remedy, REPO="demo", PROJECT="none", DECISIONS="money")
        self.assertEqual("lead", AuthorityGrantService(self.root)._require_architect("lead"))

    def test_an_install_without_the_codex_gateway_is_not_sent_to_commands_it_lacks(self) -> None:
        from floati.codex_hook_install import CodexHookInstaller, require_stop_definition_acknowledgement
        from floati.codex_hook_trust import board_guard_observation, observe_codex_waiter_hooks
        from floati.installed_reader import waiter_repair_remedy

        codex = self.base / "home" / ".codex"
        codex.mkdir()
        hooks = codex / "hooks.json"
        plan = CodexHookInstaller(source_root=self.base, bus_home=self.root.path, hooks_path=hooks,
            destination=self.base / "waiter").plan_stop_definition(hook_timeout_seconds=1800)
        hooks.write_bytes(plan["after"])

        def advice() -> list:
            with self.assertRaises(ProtocolRefusal) as refused:
                require_stop_definition_acknowledgement(preimage="a" * 64, target="b" * 64,
                    acknowledgement=None, hooks_path=hooks)
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
                return [str(observe_codex_waiter_hooks(hooks)[0]["hook_trust_remediation"]),
                        refused.exception.detail + str(refused.exception.remedy), waiter_repair_remedy()]

        for text in advice():
            self.assertNotRegex(text, "boardbus|codex-fleet-bus|Puddle")
        self.assertIn("/boardbus", board_guard_observation(hooks)["banner"], "the gateway itself keeps its own command")
        (codex / "bin").mkdir()
        (codex / "bin" / "codex-fleet-bus").write_text("#!/bin/sh\n")
        for text in advice():
            self.assertRegex(text, "boardbus|codex-fleet-bus")

    def test_hook_install_without_a_runtime_uses_the_floati_that_runs(self) -> None:
        here = Path(__file__).resolve().parents[1]
        Registry(self.root).register("writer", "claude")
        Registry(self.root).register("coder", "zcode")
        folders = {name: self.base / f"{name} folder" for name in ("cursor", "zcode", "claude")}
        settings = self.base / "settings.json"
        settings.write_text("{}")
        for harness, node, more, hooks in (
            ("cursor", "seat", "", folders["cursor"] / ".cursor/hooks.json"),
            ("zcode", "coder", "", folders["zcode"] / ".zcode/hooks.json"),
            ("claude", "writer", f" --hooks {shlex.quote(str(settings))}", settings),
        ):
            with self.subTest(harness=harness):
                folders[harness].mkdir()
                self.assert_ok(f"floati hook install --harness {harness} --as {node} --root {shlex.quote(str(self.root.path))} "
                               f"--workspace {shlex.quote(str(folders[harness]))}{more}")
                self.assertIn(str(here / "scripts" / "floati"), hooks.read_text(encoding="utf-8"))
                if harness != "claude":  # The same four words take it out again.
                    self.assert_ok(f"floati hook uninstall --harness {harness} --as {node} --root "
                                   f"{shlex.quote(str(self.root.path))} --workspace {shlex.quote(str(folders[harness]))}")
                    self.assertNotIn("scripts/floati", hooks.read_text(encoding="utf-8") if hooks.is_file() else "")

    def test_a_codex_wake_breaker_names_only_commands_that_this_install_has(self) -> None:
        from floati.wake_daemon import wake_breaker_remedy

        codex = self.base / "home" / ".codex"
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex)}):
            said = wake_breaker_remedy("codex")
            self.assertNotIn("codex-fleet-bus", said)
            command = said[said.index("floati seat board"):said.index(", then end that turn")]
            code, artifact = run_printed(command, FLEET=str(self.root.path), NODE="seat", FOLDER=str(self.workspace), KEY="take-1")
            self.assertNotEqual("arguments_invalid", artifact["evidence"].get("code"), (command, artifact))
            (codex / "bin").mkdir(parents=True)
            (codex / "bin" / "codex-fleet-bus").write_text("#!/bin/sh\n")
            self.assertIn("codex-fleet-bus PROFILE board --take-over", wake_breaker_remedy("codex"))

    def test_orchestrate_without_codex_says_so_and_leaves_the_fleet_as_it_was(self) -> None:
        from floati.adapters.codex_live import CodexAppServerAdapter
        from floati.orchestrate import FleetOrchestrator
        from floati.work import WorkLog

        plan = self.base / "plan.json"
        plan.write_text(json.dumps({"schema_version": 0, "workers": ["w1", "w2", "w3"], "items": [
            {"key": key, "title": key, "owner": owner, "needs": []} for key, owner in zip("abcd", ("w1", "w2", "w3", "w1"))]}))
        for node in ("w1", "w2", "w3"):
            Registry(self.root).register(node, "Codex")
        absent = str(self.base / "no-codex")
        (self.base / "empty").mkdir()
        before = {path: path.read_bytes() for path in self.root.path.rglob("*") if path.is_file()}
        with mock.patch("floati.adapters.codex_live._DEFAULT_COMMAND", (absent, "app-server", "--stdio")),\
                mock.patch.dict(os.environ, {"PATH": str(self.base / "empty")}):
            code, artifact = run_printed(f"floati orchestrate --root {shlex.quote(str(self.root.path))} "
                                         f"--plan {shlex.quote(str(plan))} --adapter codex --deadline 5")
        self.assertEqual((20, "orchestrate_program_missing"), (code, artifact["evidence"].get("code")), artifact)
        self.assertEqual(("Floati could not find Codex.", "Install it, or start this from a shell where `codex` works."),
                         (artifact["evidence"]["detail"], artifact["evidence"]["remedy"]))
        self.assertEqual([], WorkLog(self.root).show())
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.path.rglob("*") if path.is_file()})
        present = self.base / "codex"
        present.write_text("#!/bin/sh\n")
        present.chmod(0o755)
        self.assertIsNone(CodexAppServerAdapter((str(present),)).missing_program())
        orchestrator = FleetOrchestrator(self.root, {"codex": CodexAppServerAdapter((str(present),))}, adapter_name="codex")
        with self.assertRaises(ProtocolRefusal) as refused:  # The next thing it lacks, so the fleet is still usable.
            orchestrator._preflight(mock.Mock(workers=("w1",)))
        self.assertEqual("worker_authority_missing", refused.exception.code)

    def test_orchestrate_starts_the_codex_of_the_shell_and_only_that_one(self) -> None:
        """The real command in a shell of its own. Each `codex` here only writes down who it was, and ends."""
        from floati.planes import AuthorityGrantStore

        log = self.base / "started"
        script = f'#!/bin/sh\nprintf \'%s\\n\' "$0" >> {shlex.quote(str(log))}\nexit 1\n'
        for folder, mode in (("here", 0o755), ("plain", 0o644), ("first bin", 0o755), ("second bin", 0o755)):
            (self.base / folder).mkdir()
            (self.base / folder / "codex").write_text(script)
            (self.base / folder / "codex").chmod(mode)
        (self.base / "codex").write_text(script)  # In the current folder, for an empty entry of PATH.
        (self.base / "codex").chmod(0o755)
        for node in ("w1", "w2", "w3"):
            Registry(self.root).register(node, "Codex")
            AuthorityGrantStore(self.root).claim("work-" + node, node, 600, 300, datetime.now(timezone.utc))
        plan = self.base / "plan.json"
        plan.write_text(json.dumps({"schema_version": 0, "workers": ["w1", "w2", "w3"], "items": [
            {"key": key, "title": key, "owner": owner, "needs": []} for key, owner in zip("abcd", ("w1", "w2", "w3", "w1"))]}))
        path = os.pathsep.join(["", "here", *(str(self.base / name) for name in ("plain", "first bin", "second bin")),
                                "/usr/bin", "/bin"])
        ran = subprocess.run([sys.executable, "-B", "-m", "floati", "orchestrate", "--root", str(self.root.path), "--plan",
                              str(plan), "--adapter", "codex", "--deadline", "60"], cwd=self.base, capture_output=True, text=True,
                             timeout=120, env=dict(os.environ, PATH=path, PYTHONPATH=str(Path(__file__).resolve().parents[1])))
        self.assertEqual("degraded", json.loads(ran.stdout)["evidence"]["state"], ran.stdout + ran.stderr)
        self.assertEqual({str(self.base / "first bin" / "codex")}, set(log.read_text().splitlines()))

    def test_without_codex_on_the_path_the_fixed_place_is_used(self) -> None:
        from floati.adapters.codex_live import _DEFAULT_COMMAND
        from floati.orchestrate import codex_program

        for path in ("", ".", str(self.base)):
            with self.subTest(path=path), mock.patch.dict(os.environ, {"PATH": path}):
                self.assertEqual(_DEFAULT_COMMAND[0], codex_program())

    def test_orchestrate_names_the_grant_a_worker_lacks(self) -> None:
        from floati.orchestrate import FleetOrchestrator

        self.assert_ok(f"floati node role --root {shlex.quote(str(self.root.path))} --node lead --template architect "
            "--answer repo=demo --answer never_touch=none --answer owner_stops=money")
        orchestrator = FleetOrchestrator.__new__(FleetOrchestrator)
        orchestrator.root, orchestrator.adapters = self.root, {}
        with self.assertRaises(ProtocolRefusal) as refused:
            orchestrator._preflight(mock.Mock(workers=("seat",)))
        self.assertIn("seat", refused.exception.detail)
        self.assert_ok(refused.exception.remedy, ARCHITECT="lead", SUBJECT="seat-work")
        orchestrator._preflight(mock.Mock(workers=("seat",)))

    def test_a_finished_item_is_not_said_to_need_a_claim(self) -> None:
        self.assert_ok(f"floati init --solo me --harness Codex --root {shlex.quote(str(self.base / 'solo'))}")
        solo = "--root " + shlex.quote(str(self.base / "solo"))
        item = self.assert_ok(f"floati work add {solo} --title one")["id"]
        self.assert_ok(f"floati work claim {solo} --id {item}")
        self.assert_ok(f"floati work complete {solo} --id {item}")
        code, artifact = run_printed(f"floati work complete {solo} --id {item}")
        self.assertEqual(20, code)
        self.assertIn("already complete", artifact["evidence"]["detail"])
        self.assert_ok(artifact["evidence"]["remedy"])

    def test_the_replay_of_a_pending_work_notice_runs_as_printed(self) -> None:
        from floati.work_notification import WorkNotifications

        printed = WorkNotifications(self.root).pending(
            "work-00000000000070008000000000000000", {"recipient": "seat", "sender": "lead"})["remedy"]
        code, artifact = run_printed(printed)
        self.assertNotEqual("arguments_invalid", artifact["evidence"].get("code"), (printed, artifact))
        self.assertEqual((20, "work_unknown"), (code, artifact["evidence"].get("code")), artifact)

    def test_the_needs_you_wake_names_a_command_that_runs_as_printed(self) -> None:
        from floati.needs_you_condition import NeedsYouCondition

        condition = NeedsYouCondition.__new__(NeedsYouCondition)
        condition.root, condition.node = self.root, "seat"
        printed = condition.reason({"items": []}).splitlines()[-1].partition(": ")[2]
        code, artifact = run_printed(printed)
        self.assertIn(code, (0, 31, 32), (printed, artifact))

    def test_a_cursor_seat_that_was_only_installed_names_the_command_that_turns_its_wake_on(self) -> None:
        from floati.cursor_wait import install_cursor_hook, run_cursor_stop_wait

        runtime = self.base / "floati runtime"
        (runtime / "scripts").mkdir(parents=True)
        (runtime / "scripts" / "floati").write_text("#!/bin/sh\n", encoding="utf-8")
        install_cursor_hook(workspace=self.workspace, root=self.root.path, node="seat", runtime=runtime)

        def stop(session: str) -> str:
            output, now = io.StringIO(), [0.0]
            with mock.patch("floati.cursor_wait.Path.cwd", return_value=self.workspace):
                run_cursor_stop_wait(root=self.root.path, node="seat", runtime=runtime, deadline_seconds=2,
                    poll_seconds=1, hook_timeout_seconds=1800, stdout=output, stderr=io.StringIO(),
                    payload={"status": "completed", "conversation_id": session, "loop_count": 0},
                    clock=lambda: now[0], sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                    wait_readable=scripted_readiness(lambda seconds: now.__setitem__(0, now[0] + seconds)))
            return json.loads(output.getvalue())["followup_message"]

        first = stop("11111111-1111-4111-8111-111111111111")
        self.assertIn("cursor_wait_workspace_unbound", first)
        printed = [line for line in first.splitlines() if "waiter arm" in line]
        self.assertEqual(1, len(printed), first)
        self.assert_ok(printed[0])
        self.assertIn("armed", stop("22222222-2222-4222-8222-222222222222"))


class Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


class TerminalSentenceTests(unittest.TestCase):
    """Two refusals that a person meets first: sentences on a terminal, the same record as ever in a pipe."""

    def shown(self, *words: str) -> tuple[list[str], dict]:
        texts = []
        for stream in (Terminal(), io.StringIO()):
            with contextlib.redirect_stdout(stream):
                self.assertEqual(20, main(list(words)))
            texts.append(stream.getvalue())
        self.assertNotIn("{", texts[0])
        return texts[0].splitlines(), json.loads(texts[1])["evidence"]

    def test_uninstall_without_a_folder(self) -> None:
        from floati import uninstall

        with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as folder:
            install = Path(folder) / "my floati"
            (install / "floati").mkdir(parents=True)
            with mock.patch.object(uninstall, "__file__", str(install / "floati/uninstall.py")),\
                    mock.patch.object(uninstall, "_package_removal", return_value=None) as package:
                lines, record = self.shown("uninstall")
                self.assertEqual(["Floati needs the folder of the copy to remove.",
                                  "Run this with the folder that you gave to floati install: "
                                  "floati uninstall --destination FOLDER"], lines)
                self.assertEqual("the following arguments are required: --destination", record["detail"])
                self.assertEqual("arguments_invalid", record["code"])

                (install / ".floati-install").mkdir()
                (install / ".floati-install/manifest.v0.json").write_text("{}")
                lines, _record = self.shown("uninstall")
                self.assertEqual(["floati", "uninstall", "--destination", str(install)],
                                 shlex.split(lines[1].rpartition("run: ")[2]))

                package.return_value = "uv tool uninstall floati"
                lines, record = self.shown("uninstall")
                self.assertEqual(["This Floati was installed as a package. To remove it, run: uv tool uninstall floati"],
                                 lines)
                self.assertEqual(lines[0], record["remedy"])

    def test_another_command_without_its_arguments_keeps_its_record(self) -> None:
        with contextlib.redirect_stdout(Terminal()) as shown:
            self.assertEqual(20, main(["cross", "status"]))
        self.assertEqual("arguments_invalid", json.loads(shown.getvalue())["evidence"]["code"])

    def test_cross_status_without_a_key_store(self) -> None:
        from floati.cross_keystore import _unfinished_change

        with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as folder:
            parent = Path(folder) / "my fleets"
            parent.mkdir()
            root = FloatiRoot.open_direct_home(parent / "fleet", create=True)
            refusal = ProtocolRefusal("cross_key_store_unavailable", "fixture: no store")
            words = ["cross", "status", "--root", str(root.path)]
            for platform, step in (("darwin", "Unlock your login keychain"), ("linux", "GNOME Keyring")):
                with self.subTest(platform=platform), mock.patch("floati.cross_optin.open_backend", side_effect=refusal),\
                        mock.patch("floati.cross_optin.sys.platform", platform),\
                        mock.patch("floati.installed_reader.installed_reader_identity",
                                   return_value={"install_root": folder}) as installed:
                    lines, record = self.shown(*words)
                    if platform == "linux":
                        self.assertNotIn("secret-tool", lines[1])  # Floati's own client asks the service.
                    self.assertEqual("Floati could not use the key store of this machine, so it cannot tell whether "
                                     "cross-machine is on.", lines[0])
                    self.assertIn(step, lines[1])
                    self.assertEqual(["floati", *words], shlex.split(lines[1].rpartition("run: ")[2]))
                    self.assertEqual("fixture: no store", record["detail"])

                    enable = ["cross", "enable", "--root", str(root.path), "--resume", "--listen", "127.0.0.1:47211"]
                    with mock.patch("floati.cross_optin.require_tls"), mock.patch("floati.cross_optin.outside_seat"),\
                            mock.patch("floati.cross_channel.require_channel_directory"):
                        lines, _record = self.shown(*enable)
                    self.assertEqual("Floati could not use the key store of this machine, so nothing was turned on.", lines[0])
                    self.assertEqual(["floati", *enable], shlex.split(lines[1].rpartition("run: ")[2]))

                    unfinished = _unfinished_change(root.tenant_home)
                    with mock.patch("floati.cross_optin.open_backend", side_effect=unfinished):
                        lines, _record = self.shown(*words)
                    self.assertEqual(["A change to the key store is not finished. Run the same command again.",
                                      "If this stays, run:", shlex.join(["floati", *words, "--repair"])], lines)

                    installed.return_value = None
                    lines, _record = self.shown(*words)
                    self.assertEqual(["Cross-machine needs a Floati that was installed from a source checkout. This one "
                                      "was not.", 'The README of Floati shows how, under "Install from a source checkout".'],
                                     lines)


if __name__ == "__main__":
    unittest.main()
