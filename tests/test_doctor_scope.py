"""Package Doctor must distinguish requested checks, trust and observed work."""

from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

from floati import cli, fixture_ids
from floati.codex_wait_contract import CodexWaitSessionLedger
from floati.doctor_package import installed_doctor
from floati.events import EventLog
from floati.tui_doctor import render_doctor
from tests import test_doctor_delivery, test_stop_hold_records
from tests.test_seat_board import _SeatBoardFixture


def package_doctor(*args):
    output = io.StringIO()
    with patch.object(cli, "_package_install", return_value=True), patch.dict(
        os.environ, {"FLOATI_BUS_ROOT": "", "CODEX_HOME": os.environ["HOME"]}
    ), patch("floati.doctor_package._check_distribution", return_value={
        "version": "fixture", "entry_point": "floati:main",
    }), redirect_stdout(output):
        code = cli.main(["doctor", "--json", *args])
    return code, json.loads(output.getvalue())


def observations(root):
    evidence, _ = installed_doctor(root.path, codex_hooks=root.path / "absent-hooks.json")
    return {row["session_id"]: row for row in evidence["findings"]
            if row["code"] == "session_observation" and row["session_id"] is not None}


def assert_orphan_rejected(case, node, directory, session, steps):
    path = case.root.path / "receipts" / directory / (node + ".jsonl")
    lines = path.read_bytes().splitlines(keepends=True)
    records = [json.loads(line) for line in lines]
    case.assertEqual(steps, [row.get("phase", row.get("step")) for row in records])
    case.assertEqual(records[-1]["id"], observations(case.root)[session]["last_drain"]["receipt_id"])
    path.write_bytes(lines[-1])
    code, report = package_doctor("--root", str(case.root.path))
    case.assertEqual((35, "degraded"), (code, report["status"]))
    findings = report["evidence"]["findings"]
    case.assertTrue(any(row["code"] == "session_observation_unavailable"
                        and row["subject"] == str(path.relative_to(case.root.path)) for row in findings))
    case.assertFalse(any(row.get("session_id") == session for row in findings))
    case.assertEqual(lines[-1], path.read_bytes())


class PackageDoctorTests(unittest.TestCase):
    def test_package_deep_cannot_silently_return_the_plain_report(self):
        code, plain = package_doctor()
        self.assertEqual((0, "healthy"), (code, plain["status"]))
        code, deep = package_doctor("--deep")
        self.assertNotEqual(plain, deep, "package Doctor silently ignored --deep")
        self.assertEqual((20, "refused"), (code, deep["status"]))
        self.assertIn("--deep", deep["evidence"]["detail"])
        self.assertIn("--source", deep["evidence"]["remedy"])

    def test_old_waiter_names_an_exact_runnable_renewal(self):
        import shlex
        import tempfile
        from pathlib import Path
        from floati.codex_hook_install import CodexHookInstaller, WAITER_LAUNCHER_NAME
        from floati.root import FloatiRoot
        from tests.temp_roots import REAL_TEMP_ROOT

        with tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT) as folder, patch.dict(
                os.environ, {"HOME": folder, "CODEX_HOME": folder}):
            base = Path(folder)
            root = FloatiRoot.open_direct_home(base / "fleet", create=True)
            hooks = base / "hooks.json"
            store = base / "waiter copies"
            source = base / "old"
            for name in ("LICENSE", "scripts/" + WAITER_LAUNCHER_NAME, "floati/codex_wait.py",
                         "floati/codex_wait_contract.py"):
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("old")
            installer = CodexHookInstaller(source_root=source, bus_home=root.path,
                                           hooks_path=hooks, destination=store)
            installer._install_bundle()
            hooks.write_bytes(installer.plan_stop_definition(hook_timeout_seconds=1800)["after"])
            before = hooks.read_bytes()
            old = os.readlink(store / "current")
            code, report = package_doctor()
            rows = [r for r in report["evidence"]["findings"] if r["code"] == "codex_wait_hook_runtime"]
            self.assertEqual(1, len(rows), code)
            self.assertEqual((35, "warning"), (code, rows[0]["severity"]))
            self.assertEqual(old, os.readlink(store / "current"))
            from floati.network_setup import _WAITER_OWNER
            owner = store / _WAITER_OWNER
            owner.write_text(json.dumps({"root": str(root.path), "seed": "fixture"}))
            _, demo = package_doctor()
            warning, = [r for r in demo["evidence"]["findings"] if r["code"] == "codex_wait_hook_runtime"]
            self.assertEqual(["floati", "setup", "--root", str(root.path), "--unwire"],
                             shlex.split(warning["remediation"]))
            owner.unlink()
            argv = shlex.split(rows[0]["remediation"])
            self.assertEqual(["floati", "hook", "install"], argv[:3])
            self.assertRegex(argv[argv.index("--acknowledge-stop-hook-change") + 1],
                             r"^[0-9a-f]{64}:[0-9a-f]{64}$")
            output = io.StringIO()
            with redirect_stdout(output):
                self.assertEqual(0, cli.main(argv[1:]), output.getvalue())
            self.assertNotEqual(old, os.readlink(store / "current"))
            self.assertEqual(before, hooks.read_bytes())
            _, report = package_doctor()
            self.assertNotIn("codex_wait_hook_runtime", [r["code"] for r in report["evidence"]["findings"]])

    def test_probe_keeps_its_source_remedy(self):
        code, report = package_doctor("--probe")
        self.assertEqual((20, "refused"), (code, report["status"]))
        self.assertEqual("doctor_probe_source_required", report["evidence"]["code"])
        self.assertIn("--source", report["evidence"]["remedy"])

    def test_no_root_reports_unchecked_cache_probe_and_unknown_activity(self):
        _, report = package_doctor()
        evidence = report["evidence"]
        scopes = [row for row in evidence["findings"] if row["code"] == "package_doctor_scope"]
        self.assertEqual(1, len(scopes))
        scope, = scopes
        self.assertFalse(scope["cache_checked"])
        self.assertFalse(scope["probe_run"])
        self.assertEqual("UNKNOWN", scope["session_observations"])
        self.assertIn("UNKNOWN", render_doctor(evidence))


class SessionDispatchTests(unittest.TestCase):
    setUp = test_stop_hold_records.StopHoldRecordTests.setUp
    start = test_stop_hold_records.StopHoldRecordTests.start

    def test_latest_start_survives_exit_and_does_not_transfer_to_successor(self):
        self.ledger.close(self.start(), timestamp=test_stop_hold_records.END)
        latest = self.start(started_at="2026-10-02T12:00:02.000Z")
        self.ledger.close(latest, timestamp="2026-10-02T12:00:03.000Z")
        CodexWaitSessionLedger(self.root).arm(
            self.binding, self.consent, "successor", idempotency_key="next", take_over=True)
        before = {p: p.read_bytes() for p in self.root.path.rglob("*") if p.is_file()}
        rows = observations(self.root)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.path.rglob("*") if p.is_file()})
        self.assertEqual({self.session, "successor"}, set(rows))
        self.assertEqual(latest["timestamp"], rows[self.session]["last_dispatch"]["timestamp"])
        self.assertEqual(latest["id"], rows[self.session]["last_dispatch"]["receipt_id"])
        self.assertEqual("UNKNOWN", rows[self.session]["last_drain"])
        self.assertEqual("UNKNOWN", rows["successor"]["last_dispatch"])
        self.assertEqual("UNKNOWN", rows["successor"]["last_drain"])

    def test_unreadable_hold_is_degraded_not_a_clean_absence(self):
        self.start()
        self.path.write_bytes(b"invalid\n")
        code, report = package_doctor("--root", str(self.root.path))
        self.assertEqual((35, "degraded"), (code, report["status"]))
        self.assertTrue(any(row["code"] == "session_observation_unavailable"
                            and row["severity"] == "warning" for row in report["evidence"]["findings"]))


class SessionDrainTests(_SeatBoardFixture, unittest.TestCase):
    def test_board_completion_without_predecessors_invalidates_even_a_linked_ack(self):
        self.send("board-batch")
        result = self.board()
        self.assertIsNotNone(result["ack_receipt_id"])
        assert_orphan_rejected(self, fixture_ids.builder("floati"), "seat-board", "new-session",
                               ["started", "armed", "resumed", "drain_started", "completed"])

    def test_mcp_inbox_reports_its_bound_session_separately_from_the_cli(self):
        from floati.mcp import McpServer, run_cli_artifact

        node = fixture_ids.builder("floati")
        self.arm_session("claimed-thread")
        first = self.send("cli-first")
        code, report = run_cli_artifact([
            "inbox", "--root", str(self.root.path), "--as", node, "--session", "claimed-thread"])
        self.assertEqual(0, code, report)
        cli_ack = report["evidence"]["acknowledgment"]
        self.assertEqual([first["id"]], cli_ack["item_ids"])
        second = self.send("mcp-second")
        server = McpServer(str(self.root.path), node, "demo-codex")
        result = server.call_tool("inbox", {})["structuredContent"]
        self.assertEqual("ok", result["status"], result)
        ack = result["evidence"]["acknowledgment"]
        self.assertEqual(([second["id"]], "demo-codex"), (ack["item_ids"], ack["acting_session_id"]))
        rows = observations(self.root)
        self.assertEqual({"claimed-thread", "demo-codex"}, set(rows))
        self.assertEqual(cli_ack["id"], rows["claimed-thread"]["last_drain"]["receipt_id"])
        self.assertEqual({"kind": "ack_receipt", "timestamp": ack["timestamp"],
                          "receipt_id": ack["id"]}, rows["demo-codex"]["last_drain"])
        self.assertEqual("UNKNOWN", rows["demo-codex"]["last_dispatch"])

    def test_ack_without_its_delivery_cannot_establish_a_drain(self):
        node = fixture_ids.builder("floati")
        self.send("missing-delivery")
        _, delivery, ack = EventLog(self.root).drain(node, acting_session_id="reader")
        self.assertEqual(delivery["item_ids"], ack["item_ids"])
        (self.root.path / "receipts/deliveries" / (node + ".jsonl")).unlink()
        code, report = package_doctor("--root", str(self.root.path))
        self.assertEqual((35, "degraded"), (code, report["status"]))
        self.assertTrue(any(row["code"] == "session_observation_unavailable"
                            for row in report["evidence"]["findings"]))
        self.assertNotIn("reader", observations(self.root))

    def test_woke_is_a_dispatch_but_a_queue_is_not_and_neither_is_a_drain(self):
        from floati.wake_hold import WakeAttemptLedger, WakeHoldController

        node = fixture_ids.builder("floati")
        message = self.send("wake")
        decision = WakeHoldController(self.root).evaluate(node, idempotency_key="decision")
        for outcome in ("queued", "woke"):
            receipt = WakeAttemptLedger(self.root).record(
                recipient=node, acting_session_id=outcome, item_ids=[message["id"]],
                decision_receipt_id=decision["receipt"]["id"], message_worker_session_id=None,
                idempotency_key=outcome, outcome=outcome)
        rows = observations(self.root)
        self.assertEqual({"queued", "woke"}, set(rows))
        self.assertEqual("UNKNOWN", rows["queued"]["last_dispatch"])
        self.assertEqual(receipt["id"], rows["woke"]["last_dispatch"]["receipt_id"])
        self.assertEqual("UNKNOWN", rows["woke"]["last_drain"])

    def test_board_drain_is_session_bound_and_node_only_delivery_is_not(self):
        self.send("board")
        board = self.board()
        self.arm_session("next")
        self.send("node-only")
        self.assertTrue(EventLog(self.root).present(fixture_ids.builder("floati"))[0])
        rows = observations(self.root)
        self.assertEqual({"new-session", "next"}, set(rows))
        self.assertEqual(board["id"], rows["new-session"]["last_drain"]["receipt_id"])
        self.assertEqual("UNKNOWN", rows["new-session"]["last_dispatch"])
        self.assertEqual("UNKNOWN", rows["next"]["last_drain"])


class NativePresentationTests(test_doctor_delivery.DeliveryHealthTestBase):
    def test_registry_failure_distinguishes_skipped_inspection_from_no_activity(self):
        self.registry.register("quiet", "Codex")
        with patch("floati.doctor_package._session_findings", return_value=[]) as inspect:
            _, clean = package_doctor("--root", str(self.root.path))
            inspect.assert_called_once()
            inspect.reset_mock()
            self.registry.path.write_bytes(b"invalid\n")
            code, broken = package_doctor("--root", str(self.root.path))
            inspect.assert_not_called()
        self.assertEqual((35, "degraded"), (code, broken["status"]))
        scopes = [next(row for row in report["evidence"]["findings"]
                       if row["code"] == "package_doctor_scope") for report in (clean, broken)]
        self.assertEqual(["UNKNOWN", "UNKNOWN"], [row["session_observations"] for row in scopes])
        self.assertNotEqual(scopes[0]["detail"], scopes[1]["detail"])
        self.assertIn(scopes[1]["detail"], render_doctor(broken["evidence"]))

    def test_flushed_without_its_preparation_is_not_a_drain(self):
        node = fixture_ids.worker("alpha")
        self.registry.register(node, "Codex")
        self._send_at(1, node, node)
        test_doctor_delivery.DoctorProbeTests._publishing_sleeper(self, node)(0)
        assert_orphan_rejected(self, node, "cursor-presentations", "doctor-probe-native-session",
                               ["prepared", "flushed"])

    def test_cli_inbox_ack_supersedes_the_same_sessions_native_presentation(self):
        from floati.mcp import run_cli_artifact

        node = fixture_ids.worker("alpha")
        self.registry.register(node, "Codex")
        message = self._send_at(1, node, node)
        test_doctor_delivery.DoctorProbeTests._publishing_sleeper(self, node)(0)
        session = "doctor-probe-native-session"
        original = observations(self.root)[session]
        self.assertEqual("cursor_presentation_receipt", original["last_drain"]["kind"])
        code, report = run_cli_artifact([
            "inbox", "--root", str(self.root.path), "--as", node, "--session", session])
        self.assertEqual(0, code, report)
        ack = report["evidence"]["acknowledgment"]
        self.assertEqual(([message], session), (ack["item_ids"], ack["acting_session_id"]))
        row = observations(self.root)[session]
        self.assertEqual(original["last_dispatch"], row["last_dispatch"])
        self.assertEqual({"kind": "ack_receipt", "timestamp": ack["timestamp"],
                          "receipt_id": ack["id"]}, row["last_drain"])

    def test_flushed_native_delivery_has_distinct_dispatch_and_drain_evidence(self):
        node = fixture_ids.worker("alpha")
        self.registry.register(node, "Codex")
        self._send_at(1, node, node)
        test_doctor_delivery.DoctorProbeTests._publishing_sleeper(self, node)(0)
        rows = observations(self.root)
        self.assertIn("doctor-probe-native-session", rows)
        row = rows["doctor-probe-native-session"]
        self.assertEqual("stop_hold_receipt", row["last_dispatch"]["kind"])
        self.assertEqual("cursor_presentation_receipt", row["last_drain"]["kind"])
        self.assertNotIn("hook_armed", row)
