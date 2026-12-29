"""A supervisor retries transient faults and retires permanent refusals."""
import errno
import json
import os
import unittest
from unittest import mock

from floati.errors import ProtocolRefusal
from floati.wake_daemon_contract import DaemonCoordinate
from tests import test_wake_daemon_cli as fixtures


class JobRecoveryTests(unittest.TestCase):
    setUp = fixtures.WakeDaemonCliTests.setUp
    bind = fixtures.WakeDaemonCliTests.bind
    consent = fixtures.WakeDaemonCliTests.consent
    identity = fixtures.WakeDaemonCliTests.identity
    run_cli = fixtures.WakeDaemonCliTests.run_cli

    def serve(self):
        return self.run_cli(*self.identity("serve"), "--activation-epoch", "1")

    def prepared(self):
        self.assertEqual(self.bind()[0], 0)
        self.assertEqual(self.consent()[0], 0)

    def test_doctor_names_start_after_each_retirement(self):
        from floati.doctor import project_wake_daemon_health
        from tests.test_wake_daemon import _WakeDaemonFixture
        case = _WakeDaemonFixture()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.bind()
        case.consent()
        retired = []
        for now in (10, 30):
            daemon = case.daemon()
            daemon.run_cycle(now)
            with mock.patch.object(daemon, "run_cycle", side_effect=ProtocolRefusal(
                    "wake_daemon_idle_retired", "idle")):
                daemon.serve(lambda: False, clock=lambda: now + 1)
            retired.append(daemon.read_runtime()["last_lifecycle_receipt_id"])
            finding, = project_wake_daemon_health(case.root, currency_current=True)
            self.assertEqual(finding["severity"], "warning")
            self.assertIn("wake daemon start", finding["remediation"])
            self.assertEqual(daemon.read_runtime()["last_state"], "stopped")
        self.assertNotEqual(*retired)
        case.executable.unlink()
        finding, = project_wake_daemon_health(case.root, currency_current=True)
        self.assertRegex(finding["remediation"], r"(?s)wake daemon bind.*wake daemon start")

    def test_revoke_handles_a_damaged_binding_and_a_missing_workspace(self):
        from floati.wake_daemon_contract import AdapterBindingStore
        from tests import test_wake_daemon_launchd as mac, test_wake_daemon_systemd as linux
        for fixture in (mac.WakeDaemonLaunchAgentTests, linux.WakeDaemonSystemdUserUnitTests):
            for damage in ("workspace", "binding"):
                with self.subTest(fixture=fixture, damage=damage):
                    case = fixture()
                    self.addCleanup(case.doCleanups)
                    case.setUp()
                    manager = case.manager()
                    manager.install()
                    if damage == "binding":
                        AdapterBindingStore(case.root).path(case.coordinate).write_text("{")
                    else:
                        case.workspace.rename(case.base / "away")
                    result = manager.revoke(idempotency_key="damaged")
                    self.assertEqual(result["state"], "revoked")
                    self.assertEqual(manager.consent.last(case.coordinate)["state"], "revoked")

    def test_multi_megabyte_legacy_log_is_pruned_on_first_rotation(self):
        from floati.wake_daemon import _LOG_ROTATION_MAX_BYTES
        coordinate = DaemonCoordinate(self.root, "builder-a", "cursor")
        logs = self.root_path / "state/wake-daemon/logs"
        logs.mkdir(parents=True, exist_ok=True)
        active = logs / (coordinate.digest + ".stdout.log")
        size = 5 * _LOG_ROTATION_MAX_BYTES
        active.write_bytes(b"x" * size)
        self.assertEqual(self.serve()[0], 0)
        self.assertLessEqual(sum(p.stat().st_size for p in logs.glob("*.log")), _LOG_ROTATION_MAX_BYTES)
        prunes = self.root_path / "receipts/wake-daemon-log-prune" / coordinate.digest
        receipt, = prunes.glob("*.json")
        self.assertEqual(json.loads(receipt.read_text())["pruned_bytes"], size)

    def test_retained_codex_target_does_not_forgive_a_refused_wake(self):
        from floati.doctor import project_wake_daemon_health
        from floati.events import EventLog
        from floati.registry import Registry
        from floati.wake_daemon import WakeDaemon
        from floati.wake_daemon_adapters import CodexQueueWakeAdapter, adapter_contract_digest
        from floati.wake_daemon_contract import DaemonConsentLedger
        from tests.test_codex_binding_stable_path import CodexBindingStablePathTests
        from tests.test_wake_notice_1 import WakeBreakerAnnouncementTests

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            case = CodexBindingStablePathTests()
            case.setUp()
            self.addCleanup(case.doCleanups)
            Registry(case.root).register("sender", "architect")
            WakeBreakerAnnouncementTests.declare_architect(case)
            case.bind(legacy=True)
            DaemonConsentLedger(case.root).consent(
                case.coordinate, adapter_version="1", adapter_digest=adapter_contract_digest("codex"),
                min_poll_seconds=1, max_poll_seconds=30, max_backoff_seconds=120,
                activation_epoch=1, idempotency_key="test-consent")
            new = case.binary("2", b"#!/bin/sh\nprintf 'codex-cli 0.164.0\\n'\n")
            case.link.unlink()
            case.link.symlink_to(new)
            EventLog(case.root).send("sender", case.node, "floati", "a" * 40, "docs/x.md",
                                     "mail waits", idempotency_key="waiting")
            runner = mock.Mock()
            daemon = WakeDaemon(case.coordinate, CodexQueueWakeAdapter(case.coordinate, runner=runner))
            delays = []
            # Cap even the broken loop just past the 0.3.0 one-hour count.
            with mock.patch("floati.wake_daemon._cpu_seconds", return_value=0.0):
                daemon.serve(lambda: sum(delays) >= 3600 or len(delays) > 35,
                             clock=lambda: 1000 + sum(delays), sleep=delays.append)
            runner.assert_not_called()
            self.assertLessEqual(len(delays), 35)
            self.assertGreaterEqual(sum(delays), 3600)
            runtime = daemon.read_runtime()
            self.assertEqual(runtime["last_reason_code"], "wake_daemon_executable_digest_mismatch")
            self.assertEqual(runtime["circuit_state"], "open")
            self.assertEqual(runtime["breaker_transitions"], 1)
            notice = json.loads(WakeBreakerAnnouncementTests.notice_path(case).read_text())
            message, = WakeBreakerAnnouncementTests.architect_inbound(case)
            self.assertEqual(notice["announcement"]["message_id"], message["id"])
            finding, = project_wake_daemon_health(case.root, currency_current=True)
            self.assertEqual(finding["severity"], "warning")

    def test_repaired_binding_closes_even_without_mail(self):
        from tests.test_wake_notice_1 import WakeBreakerAnnouncementTests
        case = WakeBreakerAnnouncementTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.declare_architect()
        daemon = case.daemon()
        away = case.workspace.rename(case.base / "away")
        delays = []
        def sleep(delay):
            delays.append(delay)
            if len(delays) == 3:
                self.assertTrue(case.notice_path().exists())
                away.rename(case.workspace)
        daemon.serve(lambda: len(delays) == 5, clock=lambda: sum(delays), sleep=sleep)
        self.assertEqual(delays, [8, 8, 8, 2, 4])
        self.assertEqual(daemon.read_runtime()["circuit_state"], "closed")
        self.assertFalse(case.notice_path().exists())
        self.assertFalse(case.adapter.calls)
        opened, closed = case.architect_inbound()
        self.assertIn("BREAKER OPEN", opened["note"])
        self.assertIn("binding restored", closed["note"])

    def test_codex_hook_binding_without_daemon_consent_does_not_suggest_start(self):
        from floati.doctor import project_wake_daemon_health
        from tests.test_codex_binding_stable_path import CodexBindingStablePathTests
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            case = CodexBindingStablePathTests()
            case.setUp()
            self.addCleanup(case.doCleanups)
            case.bind(legacy=True)
            case.old.unlink()
            finding, = project_wake_daemon_health(case.root, currency_current=True)
            self.assertEqual(finding["severity"], "ok")
            self.assertNotIn("wake daemon start", str(finding))

    def test_missing_program_advice_needs_a_job_and_a_new_path(self):
        from floati.doctor import project_wake_daemon_health
        from floati.wake_daemon_contract import binding_problem
        self.assertEqual(self.bind()[0], 0)
        self.executable.unlink()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            finding, = project_wake_daemon_health(self.root, currency_current=True)
            self.assertEqual(finding["severity"], "ok")
            self.assertNotIn("wake daemon start", str(finding))
            self.assertEqual(self.consent()[0], 0)
            finding, = project_wake_daemon_health(self.root, currency_current=True)
        self.assertEqual(finding["severity"], "warning")
        advice = binding_problem(DaemonCoordinate(self.root, "builder-a", "cursor")).remedy
        self.assertIn("--executable NEW_PATH", advice)
        self.assertNotIn(str(self.executable), advice)
        self.assertIn(advice, finding["remediation"])
        self.assertIn("wake daemon start", finding["remediation"].splitlines()[-1])

    def test_missing_project_honors_existing_idle_window(self):
        from tests.test_wake_daemon import _WakeDaemonFixture
        case = _WakeDaemonFixture()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.bind()
        case.consent()
        case.send()
        daemon = case.daemon()
        daemon._stamp_idle_activity(10, daemon.run_cycle(10), 14)
        case.workspace.rename(case.base / "away")
        delays = []
        daemon.serve(lambda: bool(delays), clock=lambda: 15 * 86400, sleep=delays.append)
        self.assertFalse(delays)
        self.assertEqual(daemon.read_runtime()["last_reason_code"], "wake_daemon_idle_retired")

    def test_damaged_binding_keeps_its_refusal_until_it_heals(self):
        from tests.test_wake_daemon import _WakeDaemonFixture
        case = _WakeDaemonFixture()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.bind()
        case.consent()
        daemon = case.daemon()
        path = case.adapter.store.path(case.coordinate)
        saved = path.read_bytes()
        path.write_text("{")
        refusal = daemon._serve_refusal_record_path("wake_daemon_binding_invalid")
        delays = []
        def sleep(delay):
            delays.append(delay)
            if len(delays) == 1:
                self.assertTrue(refusal.exists())
                path.write_bytes(saved)
        daemon.serve(lambda: len(delays) == 2, clock=lambda: sum(delays), sleep=sleep)
        self.assertFalse(refusal.exists())

    def test_missing_startup_inputs_retire(self):
        for code, field, value in (
            ("wake_daemon_consent_absent", "root_path", self.root_path),
            ("direct_home_missing", "root_path", self.base / "gone"),
            ("unknown_node", "identity", lambda op: [
                "wake", "daemon", op, "--root", str(self.root_path),
                "--as", "gone-node", "--harness", "cursor"]),
        ):
            with self.subTest(code=code), mock.patch.object(self, field, value):
                rc, result = self.serve()
                self.assertEqual(rc, 0, result)
                self.assertEqual(result["evidence"]["state"], "stopped")
                self.assertEqual(result["evidence"]["reason_code"], code)

    def test_missing_binding_retires_with_receipt(self):
        from floati.wake_daemon_contract import AdapterBindingStore
        self.prepared()
        coordinate = DaemonCoordinate(self.root, "builder-a", "cursor")
        AdapterBindingStore(self.root).path(coordinate).unlink()
        rc, result = self.serve()
        self.assertEqual(rc, 0, result)
        rows = (self.root_path / "receipts/wake-daemon/builder-a.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(rows[-1])["reason_code"], "wake_daemon_binding_gone")

    def test_binding_outage_announces_once_and_heals_in_place(self):
        from tests.test_wake_daemon import _WakeDaemonFixture
        from tests.test_wake_notice_1 import WakeBreakerAnnouncementTests
        for field in ("workspace", "executable"):
            with self.subTest(field=field):
                case = _WakeDaemonFixture()
                case.setUp()
                self.addCleanup(case.doCleanups)
                case.bind()
                case.consent()
                WakeBreakerAnnouncementTests.declare_architect(case)
                case.send()
                daemon = case.daemon()
                path = getattr(case, field)
                away = path.rename(case.base / "away")
                notice = case.root.path / "state/wake-daemon/notices" / (case.coordinate.digest + ".json")
                delays = []
                def sleep(delay):
                    delays.append(delay)
                    if len(delays) <= 4:
                        self.assertEqual(case.adapter.calls, [])
                        self.assertEqual(notice.exists(), len(delays) >= 3)
                    if len(delays) == 4:
                        record = json.loads(notice.read_text())
                        self.assertEqual(record["session_id"], "cursor-session-1")
                        self.assertIn("message_id", record["announcement"])
                        self.assertIn("workspace" if field == "workspace" else "wake daemon bind",
                                      record["remedy"])
                        away.rename(path)
                daemon.serve(lambda: len(delays) >= 5, clock=lambda: sum(delays), sleep=sleep)
                self.assertEqual(delays[:4], [8] * 4)
                self.assertEqual(len(case.adapter.calls), 1)
                self.assertFalse(notice.exists())
                opens = [row["note"] for row in WakeBreakerAnnouncementTests.architect_inbound(case)
                         if "BREAKER OPEN" in row["note"]]
                self.assertEqual(len(opens), 1)
                self.assertIn(("workspace" if field == "workspace" else "wake daemon bind"), opens[0])
                self.assertEqual(daemon.read_runtime()["circuit_state"], "closed")

    def test_binding_check_does_not_retry_before_maximum_backoff(self):
        from tests.test_wake_daemon import _WakeDaemonFixture
        from subprocess import TimeoutExpired
        case = _WakeDaemonFixture()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.bind()
        case.consent()
        daemon = case.daemon()
        failures = [PermissionError(), FileNotFoundError(), TimeoutExpired("fixture", 3)]
        for code in ("wake_daemon_codex_identity_invalid", "wake_daemon_codex_binding_source_invalid",
                     "codex_wait_consent_missing", "wake_daemon_adapter_digest_mismatch"):
            failures.append(ProtocolRefusal(code, "restore the fixture"))
        delays = []
        with mock.patch.object(case.adapter, "exact_binding", side_effect=failures) as check:
            daemon.serve(lambda: len(delays) == len(failures), clock=lambda: sum(delays), sleep=delays.append)
        self.assertEqual(check.call_count, len(failures))
        self.assertEqual(delays, [8] * len(failures))
        self.assertFalse(case.adapter.calls)

    def test_wrapped_disk_error_is_retryable(self):
        from floati.wake_daemon import terminal_serve_refusal
        error = ProtocolRefusal("wake_daemon_executable_invalid", "temporary I/O failure")
        error.__cause__ = OSError(errno.ENOSPC, "full")
        self.assertFalse(terminal_serve_refusal(error))

    def test_transient_startup_faults_propagate(self):
        from floati import admin_cli
        for err in (errno.EAGAIN, errno.ENOSPC):
            with mock.patch.object(admin_cli, "_wake_daemon_coordinate",
                                   side_effect=OSError(err, "transient")):
                with self.assertRaises(OSError):
                    admin_cli._wake_daemon_serve(mock.Mock())

    def test_both_supervisors_can_manage_a_broken_job(self):
        from tests import test_wake_daemon_launchd as mac, test_wake_daemon_systemd as linux
        for fixture in (mac.WakeDaemonLaunchAgentTests, linux.WakeDaemonSystemdUserUnitTests):
            with self.subTest(fixture=fixture):
                case = fixture()
                self.addCleanup(case.doCleanups)
                case.setUp()
                manager = case.manager()
                manager.install()
                case.executable.unlink()
                with self.assertRaisesRegex(ProtocolRefusal, "executable_invalid"):
                    manager.start()
                with mock.patch("floati.admin_cli._wake_daemon_manager", return_value=manager):
                    self.root_path = case.root.path
                    rc, result = self.run_cli(*self.identity("status"))
                    self.assertEqual(rc, 0, result)
                    evidence = result["evidence"]
                    self.assertIn("wake_daemon_executable_invalid", evidence["reason_code"])
                    self.assertIn("wake daemon bind", evidence["remedy"])
                self.assertEqual(manager.stop()["state"], "stopped")
                self.assertEqual(manager.remove()["state"], "removed")

    def test_start_repairs_only_a_vanished_trusted_codex_target(self):
        from tests import test_codex_binding_stable_path as stable
        from tests import test_wake_daemon_launchd as mac
        from floati.wake_daemon_launchd import LaunchAgentManager
        from floati.wake_daemon_contract import DaemonConsentLedger
        from floati.wake_daemon_adapters import adapter_contract_digest

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            case = stable.CodexBindingStablePathTests()
            self.addCleanup(case.doCleanups)
            case.setUp()
            case.bind(legacy=True)
            DaemonConsentLedger(case.root).consent(
                case.coordinate, adapter_version="1", adapter_digest=adapter_contract_digest("codex"),
                min_poll_seconds=1, max_poll_seconds=30, max_backoff_seconds=120,
                activation_epoch=1, idempotency_key="test-consent")
            manager = LaunchAgentManager(case.coordinate, installed_launcher=self.executable,
                                         runner=mac._Launchctl())
            manager.install()
            case.old.write_bytes(b"#!/bin/sh\nexit 4\n")
            with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
                manager.start()
            new = case.upgrade(b"#!/bin/sh\nprintf 'codex-cli 0.164.0\\n'\n")
            self.assertEqual(manager.start()["state"], "running")
            self.assertEqual(case.store.read(case.coordinate)["executable"], str(new))

    def test_oversize_log_rotates_even_without_consent(self):
        from floati.wake_daemon import _LOG_ROTATION_MAX_BYTES
        coordinate = DaemonCoordinate(self.root, "builder-a", "cursor")
        logs = self.root_path / "state/wake-daemon/logs"
        logs.mkdir(parents=True, exist_ok=True)
        active = logs / (coordinate.digest + ".stderr.log")
        active.write_bytes(b"x" * (_LOG_ROTATION_MAX_BYTES + 1))
        self.assertEqual(self.serve()[0], 0)
        self.assertEqual(active.stat().st_size, 0)
        self.assertEqual(len(list(logs.glob("*.stderr.*.log"))), 1)

    def test_doctor_names_the_broken_job_before_first_poll(self):
        from floati.doctor import project_wake_daemon_health
        self.prepared()
        self.executable.unlink()
        finding, = project_wake_daemon_health(self.root, currency_current=True)
        self.assertEqual(finding["severity"], "warning")
        self.assertIn("builder-a/cursor", finding["subject"])
        self.assertIn("wake_daemon_executable_invalid", finding["detail"])
        self.assertIn("wake daemon bind", finding["remediation"])

    def test_package_doctor_also_reports_the_job(self):
        from tests.test_doctor_scope import package_doctor
        self.prepared()
        self.executable.unlink()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            rc, result = package_doctor("--root", str(self.root_path))
        rows = result["evidence"]["findings"]
        self.assertTrue(any(row["code"] == "wake_daemon_health" and
                            "wake_daemon_executable_invalid" in row["detail"] for row in rows))
        self.assertEqual(rc, 35)
