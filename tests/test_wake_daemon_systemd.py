from __future__ import annotations

from floati import fixture_ids as public_ids

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from floati.errors import ProtocolRefusal
from floati.registry import Registry
from floati.root import FloatiRoot
from floati.wake_daemon_adapters import adapter_contract_digest
from floati.wake_daemon_contract import (
    AdapterBindingStore,
    DaemonConsentLedger,
    DaemonCoordinate,
)
from tests.operator_identity import assert_source_names_no_operator
from tests.readiness import run_process
from tests.temp_roots import REAL_TEMP_ROOT
from tests.test_wake_daemon_launchd import check_remove_stops_first, check_revoke_keeps_an_unproven_job


# Captured on a Linux host with systemd 255 (255.4-1ubuntu8.18), 23 December 2026: `systemctl --user is-active` of a
# unit that is not loaded. The exit code, stdout and stderr.
_CAPTURED_NOT_LOADED = (4, "inactive\n", "")


class _Systemctl:
    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.is_active_returncode = 3
        self.is_active_stdout: str | None = None
        self.show_stdout = ""

    def __call__(self, argv: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        returncode = self.is_active_returncode if argv[2] == "is-active" else 0
        # systemd always answers with a word; the exit code alone does not say that a unit is stopped.
        word = {0: "active\n", 3: "inactive\n"}.get(returncode, "") if self.is_active_stdout is None else self.is_active_stdout
        stdout = {"show": self.show_stdout, "is-active": word}.get(argv[2], "")
        if argv[2] == "stop":  # A stopped unit is inactive afterwards.
            self.is_active_returncode = 3
        return subprocess.CompletedProcess(argv, returncode, stdout, "")


class WakeDaemonSystemdUserUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet-alpha", create=True)
        Registry(self.root).register(public_ids.builder("a"), "worker")
        self.coordinate = DaemonCoordinate(self.root, public_ids.builder("a"), "cursor")
        self.workspace = self.base / "workspace"
        self.workspace.mkdir()
        self.executable = self.base / "cursor-agent"
        self.executable.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.executable.chmod(0o700)
        AdapterBindingStore(self.root).write(
            self.coordinate,
            session_id="cursor-session-1",
            workspace=self.workspace,
            executable=self.executable,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("cursor"),
            binding_epoch=1,
        )
        DaemonConsentLedger(self.root).consent(
            self.coordinate,
            adapter_version="1",
            adapter_digest=adapter_contract_digest("cursor"),
            min_poll_seconds=1,
            max_poll_seconds=30,
            max_backoff_seconds=120,
            activation_epoch=1,
            idempotency_key="systemd-consent",
        )
        self.launcher = self.base / "installed" / "scripts" / "floati"
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.launcher.chmod(0o700)
        self.user_units = self.base / "systemd" / "user"
        self.systemctl = self.base / "host-bin" / "systemctl"
        self.systemctl.parent.mkdir()
        self.systemctl.write_bytes(b"#!/bin/sh\nexit 0\n")
        self.systemctl.chmod(0o700)
        self.runner = _Systemctl()

    def manager(self, **overrides):
        from floati.wake_daemon_systemd import SystemdUserUnitManager

        kwargs = {
            "installed_launcher": self.launcher,
            "user_units_directory": self.user_units,
            "runner": self.runner,
            "systemctl_locator": lambda: str(self.systemctl),
        }
        kwargs.update(overrides)
        return SystemdUserUnitManager(self.coordinate, **kwargs)

    def test_module_imports_and_exposes_the_launchd_twin(self) -> None:
        from floati.wake_daemon_systemd import SystemdUserUnitManager

        self.assertTrue(callable(SystemdUserUnitManager.preview))
        self.assertTrue(callable(SystemdUserUnitManager.install))
        self.assertTrue(callable(SystemdUserUnitManager.start))
        self.assertTrue(callable(SystemdUserUnitManager.status))
        self.assertTrue(callable(SystemdUserUnitManager.stop))
        self.assertTrue(callable(SystemdUserUnitManager.remove))
        self.assertTrue(callable(SystemdUserUnitManager.revoke))

    def test_shipped_source_has_no_owner_home_literal(self) -> None:
        assert_source_names_no_operator(self, "floati/wake_daemon_systemd.py")

    def test_default_user_units_directory_is_path_home(self) -> None:
        manager = self.manager()
        from floati.wake_daemon_systemd import SystemdUserUnitManager

        defaulted = SystemdUserUnitManager(
            self.coordinate,
            installed_launcher=self.launcher,
            runner=self.runner,
        )
        self.assertEqual(
            Path.home() / ".config" / "systemd" / "user",
            defaulted.user_units_directory,
        )
        self.assertTrue(defaulted.daemon_instance_id.startswith("systemd-"))
        self.assertNotEqual(manager.user_units_directory, defaulted.user_units_directory)

    def test_preview_is_deterministic_closed_user_unit_and_contains_no_listener(self) -> None:
        preview = self.manager().preview()
        encoded = preview["encoded"]
        self.assertIsInstance(encoded, bytes)
        text = encoded.decode("utf-8")
        self.assertIn("[Unit]\n", text)
        self.assertIn("[Service]\n", text)
        self.assertIn("[Install]\n", text)
        self.assertIn("Type=simple\n", text)
        self.assertIn("WantedBy=default.target\n", text)
        self.assertEqual(
            [
                str(self.launcher),
                "wake",
                "daemon",
                "serve",
                "--root",
                str(self.root.path),
                "--as",
                public_ids.builder("a"),
                "--harness",
                "cursor",
                "--activation-epoch",
                "1",
            ],
            preview["program_arguments"],
        )
        for argument in preview["program_arguments"]:
            self.assertIn(argument, text)
        self.assertEqual(
            hashlib.sha256(encoded).hexdigest(),
            preview["plist_digest"],
        )
        lowered = encoded.lower()
        self.assertNotIn(b"listenstream", lowered)
        self.assertNotIn(b"sockets", lowered)
        self.assertNotIn(b"socket=", lowered)
        self.assertEqual([], self.runner.calls)

    def test_preview_refuses_consent_and_binding_digest_mismatch(self) -> None:
        AdapterBindingStore(self.root).write(
            self.coordinate,
            session_id="cursor-session-1",
            workspace=self.workspace,
            executable=self.executable,
            adapter_version="1",
            adapter_digest="0" * 64,
            binding_epoch=2,
        )
        with self.assertRaisesRegex(ProtocolRefusal, "adapter_digest_mismatch"):
            self.manager().preview()

    def test_program_arguments_execute_installed_shell_launcher_directly(self) -> None:
        preview = self.manager().preview()
        completed = run_process(
            preview["program_arguments"],
            "systemd fixture launcher exits",
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(0, completed.returncode, completed.stderr)

    def test_install_is_digest_exact_and_never_calls_systemctl(self) -> None:
        installed = self.manager().install()
        path = Path(installed["plist_path"])
        self.assertTrue(path.name.endswith(".service"))
        self.assertEqual(installed["plist_digest"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(0o600, path.stat().st_mode & 0o777)
        self.assertEqual([], self.runner.calls)

    def test_start_refuses_missing_or_mismatched_unit_then_uses_fixed_user_vectors(self) -> None:
        manager = self.manager()
        with self.assertRaisesRegex(ProtocolRefusal, "supervisor_missing"):
            manager.start()
        self.assertEqual([], self.runner.calls)

        manager.install()
        manager.unit_path.write_bytes(b"changed\n")
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.start()
        self.assertEqual([], self.runner.calls)

        manager.unit_path.write_bytes(manager.preview()["encoded"])
        started = manager.start()
        unit = manager.unit_name
        self.assertEqual("running", started["state"])
        self.assertEqual(
            [
                (str(self.systemctl), "--user", "daemon-reload"),
                (str(self.systemctl), "--user", "start", unit),
            ],
            self.runner.calls,
        )

    def test_linux_control_ignores_path_decoy_and_keeps_fixed_user_vectors(self) -> None:
        decoy = self.base / "decoy-bin" / "systemctl"
        decoy.parent.mkdir()
        decoy.write_bytes(b"#!/bin/sh\nexit 0\n")
        decoy.chmod(0o700)
        manager = self.manager(systemctl_locator=None)
        manager.install()

        with patch("floati.wake_daemon_systemd.sys.platform", "linux"), patch(
            "floati.wake_daemon_systemd.SYSTEMCTL_CANDIDATES",
            (str(self.systemctl),),
            create=True,
        ), patch.dict(os.environ, {"PATH": str(decoy.parent)}, clear=True):
            started = manager.start()

        self.assertEqual("running", started["state"])
        self.assertEqual(
            [
                (str(self.systemctl), "--user", "daemon-reload"),
                (str(self.systemctl), "--user", "start", manager.unit_name),
            ],
            self.runner.calls,
        )

    def test_systemctl_allowlist_uses_the_same_derived_executable(self) -> None:
        manager = self.manager()
        valid = (
            str(self.systemctl),
            "--user",
            "is-active",
            manager.unit_name,
        )
        manager._systemctl(valid)
        self.assertEqual([valid], self.runner.calls)

        with self.assertRaisesRegex(ProtocolRefusal, "systemctl_vector_invalid"):
            manager._systemctl(
                (
                    str(self.systemctl),
                    "--system",
                    "is-active",
                    manager.unit_name,
                )
            )
        self.assertEqual([valid], self.runner.calls)

    def test_linux_control_names_absent_fixed_systemctl_candidates(self) -> None:
        candidates = ("/missing/usr/bin/systemctl", "/missing/bin/systemctl")
        manager = self.manager(runner=None, systemctl_locator=None)
        manager.install()

        with patch("floati.wake_daemon_systemd.sys.platform", "linux"), patch(
            "floati.wake_daemon_systemd.SYSTEMCTL_CANDIDATES",
            candidates,
            create=True,
        ):
            with self.assertRaises(ProtocolRefusal) as caught:
                manager.start()

        self.assertEqual("wake_daemon_systemctl_unavailable", caught.exception.code)
        self.assertEqual(
            "systemctl executable is absent from fixed candidates: "
            "/missing/usr/bin/systemctl, /missing/bin/systemctl",
            caught.exception.detail,
        )

    def test_status_maps_is_active_exit_codes(self) -> None:
        manager = self.manager()
        manager.install()
        self.runner.is_active_returncode = 0
        self.assertEqual("running", manager.status()["state"])
        self.runner.is_active_returncode = 3
        stopped = manager.status()
        self.assertEqual("stopped", stopped["state"])
        self.assertEqual("wake_daemon_process_absent", stopped["reason_code"])
        self.runner.is_active_returncode, self.runner.is_active_stdout, _ = _CAPTURED_NOT_LOADED
        unloaded = manager.status()
        self.assertEqual(("stopped", "wake_daemon_process_absent"), (unloaded["state"], unloaded["reason_code"]))
        self.runner.is_active_returncode, self.runner.is_active_stdout = 1, ""
        unknown = manager.status()
        self.assertEqual("unknown", unknown["state"])
        self.assertEqual("wake_daemon_process_unknown", unknown["reason_code"])

    def test_stop_proves_absence_or_names_what_it_saw(self) -> None:
        """WD-2 (d), ruling msg-01a08d3b03cc7509853f5e07a3219b28.

        The OLD pin here asserted state ``unknown`` under ``ok`` - the exact
        defect the 2026-09-10 dispatch measured. The old assertion was
        pinning the defect; this amendment pins the contract instead, and
        on the pre-fix tree this test fails (the old verb could only answer
        unknown once is-active did not return exactly 3).
        """

        manager = self.manager()
        manager.install()
        stopped = manager.stop()
        self.assertEqual("stopped", stopped["state"])
        self.assertEqual("wake_daemon_process_absent", stopped["reason_code"])
        self.assertEqual(3, stopped["observation"]["is_active_returncode"])
        self.assertNotIn("stop", [call[2] for call in self.runner.calls])

        self.runner.is_active_returncode = 0
        self.runner.show_stdout = "4242\n"
        unproven = self.manager(pid_alive=lambda pid: True).stop()
        self.assertEqual("stop_unproven", unproven["state"])
        self.assertEqual("wake_daemon_stop_unproven", unproven["reason_code"])
        self.assertEqual(4242, unproven["observation"]["observed_pid"])
        self.assertIs(True, unproven["observation"]["pid_alive"])
        self.assertNotEqual("unknown", unproven["state"])

    def test_remove_refuses_digest_drift_without_deleting_then_removes_exact_unit(self) -> None:
        manager = self.manager()
        installed = manager.install()
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.remove(expected_plist_digest="0" * 64)
        self.assertTrue(manager.unit_path.exists())

        manager.unit_path.write_bytes(b"changed\n")
        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.remove(expected_plist_digest=installed["plist_digest"])
        self.assertTrue(manager.unit_path.exists())

        manager.unit_path.write_bytes(manager.preview()["encoded"])
        removed = manager.remove(expected_plist_digest=installed["plist_digest"])
        self.assertEqual("removed", removed["state"])
        self.assertFalse(manager.unit_path.exists())

    def test_remove_only_prunes_empty_directories_created_by_install(self) -> None:
        """A scratch HOME returns to its original directories after removal."""
        for scenario in ("empty", "config", "systemd", "user", "foreign", "replaced", "rolled", "epoch-rolled", "reinstalled", "swapped", "restore-conflict"):
            with self.subTest(scenario=scenario):
                home = self.base / ("home-" + scenario)
                home.mkdir()
                units = home / ".config" / "systemd" / "user"
                existing = {"config": units.parent.parent, "systemd": units.parent,
                            "user": units}.get(scenario)
                if existing is not None:
                    existing.mkdir(parents=True)
                with patch.dict(os.environ, {"HOME": str(home)}):
                    manager = self.manager(user_units_directory=None)
                    manager.install()
                    if scenario == "foreign":
                        (units / "foreign.service").write_text("foreign\n")
                    if scenario == "replaced":
                        units.rename(home / "saved-user")
                        units.mkdir()
                        (home / "saved-user" / manager.unit_name).rename(manager.unit_path)
                    if scenario == "rolled":
                        policy = self.root.path / "state" / "ledger-policy.json"
                        policy.write_text(json.dumps({"schema_version": 0, "max_bytes": 1,
                                                      "max_age_days": 3650}))
                        for _ in range(12):
                            manager.install()
                        manager.stop()
                    if scenario == "epoch-rolled":
                        from datetime import datetime, timezone
                        from floati.bus_epoch import roll_bus_epoch
                        from floati.jsonl import read_records_snapshot
                        from floati.planes import AuthorityGrantStore
                        from floati.wake_daemon_contract import DAEMON_KINDS
                        from floati.wake_daemon_roll import lifecycle_relative

                        relative = lifecycle_relative(self.coordinate.node_id)
                        before = read_records_snapshot(self.root, relative, allowed_kinds=DAEMON_KINDS)
                        ownership = [row for row in before
                                     if row["kind"] == "wake_daemon_directory_ownership_record"]
                        self.assertTrue(ownership, "install must retain directory ownership before rolling")
                        AuthorityGrantStore(self.root).grant_exact(
                            "bus-epoch-roll", self.coordinate.node_id, 1, datetime.now(timezone.utc),
                        )
                        rolled = roll_bus_epoch(
                            self.root, actor=self.coordinate.node_id, idempotency_key="directory-ownership-roll",
                        )
                        self.assertEqual("bus_epoch_roll_receipt", rolled["receipt"]["kind"])
                        after = read_records_snapshot(self.root, relative, allowed_kinds=DAEMON_KINDS)
                        self.assertEqual(before, after)
                    if scenario == "reinstalled":
                        manager.remove()
                        existing = units.parent
                        existing.mkdir(parents=True)
                        manager.install()
                    # A fresh invocation and repeated install must retain ownership.
                    self.manager(user_units_directory=None).install()
                    if scenario in {"swapped", "restore-conflict"}:
                        from floati.wake_daemon_systemd import _rename_directory_noreplace

                        swapped = False
                        raced_identity = None

                        def replace_directory(parent_fd, source, target):
                            nonlocal swapped, raced_identity
                            if source == "user" and not swapped:
                                swapped = True
                                units.rename(home / "saved-user")
                                units.mkdir()
                            if target == "user" and scenario == "restore-conflict":
                                units.mkdir()
                                raced_identity = units.stat().st_ino
                            return _rename_directory_noreplace(parent_fd, source, target)

                        with patch("floati.wake_daemon_systemd._rename_directory_noreplace", side_effect=replace_directory):
                            self.manager(user_units_directory=None).remove()
                        if scenario == "restore-conflict":
                            self.assertEqual(raced_identity, units.stat().st_ino)
                    else:
                        self.manager(user_units_directory=None).remove()
                if scenario in {"foreign", "replaced", "swapped", "restore-conflict"}:
                    self.assertTrue(units.is_dir())
                elif existing is not None:
                    self.assertTrue(existing.is_dir())
                    self.assertEqual([], list(existing.iterdir()))
                else:
                    self.assertEqual([], list(home.iterdir()))

    def test_uninstall_sweep_prunes_only_its_created_unit_directories(self) -> None:
        """The public uninstall path consumes the unit install's ownership."""
        from floati.uninstall import UninstallWriter

        for scenario in ("empty", "systemd", "shared", "retired", "legacy", "append-failed"):
            with self.subTest(scenario=scenario):
                preexisting = scenario == "systemd"
                home = self.base / ("sweep-home-" + scenario)
                home.mkdir()
                units = home / ".config" / "systemd" / "user"
                if preexisting:
                    units.parent.mkdir(parents=True)
                destination = self.base / ("sweep-install-" + scenario)
                tool = destination / "scripts" / "floati"
                tool.parent.mkdir(parents=True)
                tool.write_bytes(b"tool\n")
                tool.chmod(0o700)
                manager = self.manager(user_units_directory=units, installed_launcher=tool)
                if scenario in {"legacy", "append-failed"}:
                    from floati.wake_daemon_contract import DaemonLifecycleLedger

                    with patch.object(
                        DaemonLifecycleLedger, "record_directory_ownership", create=True,
                        side_effect=OSError("ownership append unavailable") if scenario == "append-failed" else None,
                        return_value=None,
                    ):
                        installed = manager.install()
                    self.assertEqual("installed", installed["state"])
                else:
                    manager.install()
                if scenario == "shared":
                    from floati.wake_daemon_systemd import SystemdUserUnitManager

                    Registry(self.root).register(public_ids.builder("b"), "worker")
                    other = DaemonCoordinate(self.root, public_ids.builder("b"), "cursor")
                    AdapterBindingStore(self.root).write(
                        other, session_id="other-session", workspace=self.workspace,
                        executable=self.executable, adapter_version="1",
                        adapter_digest=adapter_contract_digest("cursor"), binding_epoch=1,
                    )
                    DaemonConsentLedger(self.root).consent(
                        other, adapter_version="1", adapter_digest=adapter_contract_digest("cursor"),
                        min_poll_seconds=1, max_poll_seconds=30, max_backoff_seconds=120,
                        activation_epoch=1, idempotency_key="other-consent",
                    )
                    SystemdUserUnitManager(
                        other, installed_launcher=tool, user_units_directory=units,
                        runner=self.runner,
                    ).install()
                if scenario == "retired":
                    Registry(self.root).retire(self.coordinate.node_id)
                metadata = destination / ".floati-install" / "manifest.v0.json"
                metadata.parent.mkdir()
                metadata.write_text(json.dumps({
                    "schema_version": 0, "source_ref": "refs/heads/main", "source_sha": "a" * 40,
                    "files": [{"path": "scripts/floati", "sha256": hashlib.sha256(tool.read_bytes()).hexdigest()}],
                }))
                result = UninstallWriter(
                    destination, wake_sweep=True,
                    launch_agents_directory=home / "Library" / "LaunchAgents",
                    user_units_directory=units, supervisor_runner=self.runner,
                    systemctl_locator=lambda: str(self.systemctl),
                ).run()
                self.assertEqual(2 if scenario == "shared" else 1, len(result["wake_daemons_removed"]))
                if scenario in {"legacy", "append-failed"}:
                    self.assertTrue(units.is_dir())
                    self.assertEqual([], list(units.iterdir()))
                elif preexisting:
                    self.assertTrue(units.parent.is_dir())
                    self.assertEqual([], list(units.parent.iterdir()))
                else:
                    self.assertEqual([], list(home.iterdir()))

    def test_every_digest_mismatch_refusal_names_an_action_and_the_exact_path(
        self,
    ) -> None:
        """Catches the remedy shipping on one platform's artifact only.

        Not a mirror of the LaunchAgent case: the two supervisors name
        DIFFERENT files and different fields (ExecStart, not
        ProgramArguments[0]), so a remedy that were shared would send a reader
        on this platform to a plist that does not exist. The text is separate,
        and text nothing executes is a draft.
        """
        manager = self.manager()
        manager.install()
        exact = manager.preview()["encoded"]
        installed_digest = manager.preview()["plist_digest"]

        raised: list[ProtocolRefusal] = []

        manager.unit_path.write_bytes(b"changed\n")
        with self.assertRaises(ProtocolRefusal) as drifted:
            manager.start()
        raised.append(drifted.exception)
        with self.assertRaises(ProtocolRefusal) as stale:
            manager.remove(expected_plist_digest=installed_digest)
        raised.append(stale.exception)

        manager.unit_path.write_bytes(exact)
        with self.assertRaises(ProtocolRefusal) as wrong_digest:
            manager.remove(expected_plist_digest="0" * 64)
        raised.append(wrong_digest.exception)

        manager.unit_path.chmod(0o000)
        with self.assertRaises(ProtocolRefusal) as unreadable:
            manager.start()
        raised.append(unreadable.exception)
        manager.unit_path.chmod(0o600)

        manager.unit_path.unlink()
        foreign = self.base / "foreign-remedy.service"
        foreign.write_bytes(exact)
        manager.unit_path.symlink_to(foreign)
        with self.assertRaises(ProtocolRefusal) as symlinked:
            manager.start()
        raised.append(symlinked.exception)

        self.assertEqual(
            ["wake_daemon_supervisor_digest_mismatch"] * 5,
            [failure.code for failure in raised],
        )
        for failure in raised:
            self.assertIsInstance(failure.remedy, str)
            self.assertNotEqual("", str(failure.remedy).strip())
            self.assertIn(str(manager.unit_path), str(failure.remedy))
            self.assertIn("ExecStart", str(failure.remedy))

    def test_revoke_refuses_a_symlinked_unit_without_closing_consent(self) -> None:
        manager = self.manager()
        target = self.base / "foreign.service"
        target.write_bytes(manager.preview()["encoded"])
        manager.user_units_directory.mkdir(parents=True)
        manager.unit_path.symlink_to(target)

        with self.assertRaisesRegex(ProtocolRefusal, "digest_mismatch"):
            manager.revoke(idempotency_key="symlink-revoke")
        self.assertTrue(manager.unit_path.is_symlink())
        self.assertEqual(
            "active",
            DaemonConsentLedger(self.root).require_active(self.coordinate)["state"],
        )

    def test_revoke_deletes_the_exact_unit_and_reports_revoked_when_no_pid_is_observable(
        self,
    ) -> None:
        """WD-2 (d) ruling: pidless revoke -> revoked.

        The OLD pin asserted revoked state ``unknown`` when is-active
        answered 0 - the same prove-nothing defect as the stop verb. With
        no MainPID observable there is no live process to prove, the unit
        is removed, and the receipt says revoked. Fails on the pre-fix
        tree, which answered unknown here.
        """

        manager = self.manager()
        manager.install()
        self.runner.is_active_returncode = 0
        revoked = manager.revoke(idempotency_key="systemd-revoke")
        self.assertEqual("revoked", revoked["state"])
        self.assertFalse(manager.unit_path.exists())
        with self.assertRaisesRegex(ProtocolRefusal, "consent_absent"):
            DaemonConsentLedger(self.root).require_active(self.coordinate)

    def test_remove_stops_the_job_first_and_keeps_the_unit_without_a_proof(self) -> None:
        check_remove_stops_first(self, self.manager, "unit_path", self.running)

    def test_revoke_without_a_proof_keeps_the_unit_and_the_same_command_finishes_it(self) -> None:
        check_revoke_keeps_an_unproven_job(self, self.manager, "unit_path", self.running)

    def running(self) -> None:
        self.runner.is_active_returncode, self.runner.show_stdout = 0, "4242\n"

    def test_default_runner_on_non_linux_is_typed_absence(self) -> None:
        if sys.platform.startswith("linux"):
            self.skipTest("Linux live systemd activate is row 20, not this sitting")
        manager = self.manager(runner=None)
        manager.install()
        with self.assertRaisesRegex(ProtocolRefusal, "systemd_unmeasurable"):
            manager.start()
        with self.assertRaisesRegex(ProtocolRefusal, "systemd_unmeasurable"):
            manager.status()
        with self.assertRaisesRegex(ProtocolRefusal, "systemd_unmeasurable"):
            manager.stop()

    def test_live_systemctl_user_is_absent_or_unmeasurable_on_this_darwin_seat(self) -> None:
        """Filesystem fact only. Never treat Darwin systemctl as a Linux pass."""
        if sys.platform.startswith("linux"):
            self.skipTest("Linux live systemd is the LX-phase conformance row")
        which = shutil.which("systemctl")
        if which is not None:
            self.fail(
                f"systemctl is on PATH at {which}; Darwin still must not claim a "
                "Linux user-unit pass — default-runner start is typed unmeasurable"
            )

    def test_linux_cli_selects_systemd_and_darwin_keeps_launchd(self) -> None:
        from floati.admin_cli import _wake_daemon_manager
        from floati.wake_daemon_launchd import LaunchAgentManager
        from floati.wake_daemon_systemd import SystemdUserUnitManager

        with patch("floati.admin_cli.sys.platform", "linux"):
            selected = _wake_daemon_manager(self.coordinate)
            self.assertIsInstance(selected, SystemdUserUnitManager)
        with patch("floati.admin_cli.sys.platform", "darwin"):
            selected = _wake_daemon_manager(self.coordinate)
            self.assertIsInstance(selected, LaunchAgentManager)


if __name__ == "__main__":
    unittest.main()
