from __future__ import annotations

import hashlib
import json
import os
import errno
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch
from pathlib import Path, PurePosixPath

from floati.errors import ProtocolRefusal
from floati.uninstall import UninstallWriter, _owned_tool_path
from floati.root import FloatiRoot


class UninstallWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.destination = self.base / "install"
        self.destination.mkdir()

    @staticmethod
    def digest(payload: bytes) -> str:
        return hashlib.sha256(payload).hexdigest()

    def install_file(self, relative: str, payload: bytes) -> dict[str, str]:
        path = self.destination / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return {"path": relative, "sha256": self.digest(payload)}

    def write_manifest(
        self,
        entries: list[dict[str, str]],
        *,
        schema_version: int = 0,
        ownership: dict[str, object] | None = None,
    ) -> Path:
        metadata = self.destination / ".floati-install" / "manifest.v0.json"
        metadata.parent.mkdir()
        payload: dict[str, object] = {
            "schema_version": schema_version,
            "source_ref": "refs/heads/main",
            "source_sha": "a" * 40,
            "files": entries,
        }
        if ownership is not None:
            payload["ownership"] = ownership
        metadata.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return metadata

    def test_uninstall_removes_the_python_a_person_chose(self) -> None:
        owned = self.install_file("scripts/floati", b"#!/bin/sh\n")
        metadata = self.write_manifest([owned])
        choice = metadata.with_name("python")
        choice.write_bytes(b"/absolute/python3.13\n")
        note = metadata.with_name("host-photograph.taken")
        note.write_bytes(b"kept\n")
        row = {"path": ".floati-install/python", "sha256": self.digest(b"/absolute/python3.13\n")}

        planned = UninstallWriter(self.destination, dry_run=True).run()
        self.assertIn(row, planned["removal_receipts"])
        self.assertTrue(choice.exists())
        done = UninstallWriter(self.destination).run()

        self.assertIn(row, done["removal_receipts"])
        self.assertEqual([".floati-install/host-photograph.taken"], done["retained_records"])
        self.assertEqual([note], list(metadata.parent.iterdir()))

    def test_uninstall_accepts_strict_schema_v1_ownership_metadata(self) -> None:
        """Catches v1 installs becoming impossible to remove safely."""

        owned = self.install_file("scripts/floati", b"#!/bin/sh\n")
        ownership = {
            "kind": "floati_standalone",
            "destination": str(self.destination.resolve()),
            "entrypoint": "scripts/floati",
            "entrypoint_sha256": owned["sha256"],
            "manager": None,
            "remedy": None,
        }
        self.write_manifest(
            [owned], schema_version=1, ownership=ownership
        )

        try:
            result = UninstallWriter(self.destination).run()
        except ProtocolRefusal as exc:
            self.fail(f"strict schema-v1 metadata must remain uninstallable: {exc}")

        self.assertEqual(2, result["removed_count"])
        self.assertFalse((self.destination / "scripts/floati").exists())

    def test_uninstall_preserves_every_file_absent_from_the_ownership_manifest(self) -> None:
        """Catches recursive destination pruning that deletes a foreign file."""
        owned = self.install_file("floati/runtime.py", b"owned\n")
        foreign = self.destination / "operator-notes.txt"
        foreign.write_text("not installed by Floati\n", encoding="utf-8")
        self.write_manifest([owned])

        result = UninstallWriter(self.destination).run()

        self.assertFalse((self.destination / "floati/runtime.py").exists())
        self.assertEqual("not installed by Floati\n", foreign.read_text(encoding="utf-8"))
        self.assertEqual(["operator-notes.txt"], result["foreign_preserved"])

    def test_uninstall_never_opens_or_removes_a_bus_ledger_inside_the_destination(self) -> None:
        """Catches uninstall treating durable bus data as disposable tool bytes."""
        owned = self.install_file("scripts/floati", b"#!/bin/sh\n")
        ledger = self.destination / "demo-fleet" / "registry" / "entries.jsonl"
        ledger.parent.mkdir(parents=True)
        ledger.write_bytes(b"durable ledger bytes\n")
        before = ledger.stat()
        self.write_manifest([owned])

        result = UninstallWriter(self.destination).run()

        after = ledger.stat()
        self.assertEqual(b"durable ledger bytes\n", ledger.read_bytes())
        self.assertEqual((before.st_dev, before.st_ino), (after.st_dev, after.st_ino))
        self.assertEqual(
            "Bus roots and ledgers are retained; uninstall removes tool files only.",
            result["data_retention_notice"],
        )

    def test_dry_run_lists_the_complete_digest_bound_removal_set_without_mutation(self) -> None:
        """Catches a partial preview or a dry run that mutates installed bytes."""
        first = self.install_file("floati/a.py", b"a\n")
        second = self.install_file("scripts/floati", b"b\n")
        metadata = self.write_manifest([first, second])
        metadata_digest = self.digest(metadata.read_bytes())
        before = {
            path.relative_to(self.destination): path.read_bytes()
            for path in self.destination.rglob("*")
            if path.is_file()
        }

        result = UninstallWriter(self.destination, dry_run=True).run()

        self.assertTrue(result["dry_run"])
        self.assertEqual(
            [
                {"path": "floati/a.py", "sha256": first["sha256"]},
                {"path": "scripts/floati", "sha256": second["sha256"]},
                {
                    "path": ".floati-install/manifest.v0.json",
                    "sha256": metadata_digest,
                },
            ],
            result["removal_receipts"],
        )
        self.assertEqual(
            before,
            {
                path.relative_to(self.destination): path.read_bytes()
                for path in self.destination.rglob("*")
                if path.is_file()
            },
        )
        self.assertTrue(metadata.is_file())

    def test_uninstall_refuses_a_missing_manifest_without_removing_any_file(self) -> None:
        """Catches uninstall guessing ownership when installation metadata is absent."""
        installed = self.destination / "floati/runtime.py"
        installed.parent.mkdir()
        installed.write_text("unknown ownership\n", encoding="utf-8")

        with self.assertRaises(ProtocolRefusal) as raised:
            UninstallWriter(self.destination).run()

        self.assertEqual("uninstall_manifest_missing", raised.exception.code)
        self.assertEqual("unknown ownership\n", installed.read_text(encoding="utf-8"))

    def test_uninstall_refuses_any_digest_mismatch_before_removing_an_owned_file(self) -> None:
        """Catches mutation beginning before all manifest identities are validated."""
        first = self.install_file("floati/a.py", b"a\n")
        second = self.install_file("floati/b.py", b"b\n")
        self.write_manifest([first, second])
        (self.destination / "floati/b.py").write_bytes(b"foreign replacement\n")

        with self.assertRaises(ProtocolRefusal) as raised:
            UninstallWriter(self.destination).run()

        self.assertEqual("uninstall_manifest_mismatch", raised.exception.code)
        self.assertEqual(b"a\n", (self.destination / "floati/a.py").read_bytes())
        self.assertEqual(b"foreign replacement\n", (self.destination / "floati/b.py").read_bytes())

    def test_uninstall_refuses_same_inode_same_size_content_drift_at_removal_boundary(self) -> None:
        """Catches an in-place foreign rewrite between preflight and unlink."""
        owned = self.install_file("floati/a.py", b"a\n")
        self.write_manifest([owned])
        writer = UninstallWriter(self.destination)
        load_manifest = writer._load_manifest

        def load_then_replace(destination: Path):
            result = load_manifest(destination)
            (self.destination / "floati/a.py").write_bytes(b"z\n")
            return result

        writer._load_manifest = load_then_replace  # type: ignore[method-assign]

        with self.assertRaises(ProtocolRefusal) as raised:
            writer.run()

        self.assertEqual("uninstall_manifest_mismatch", raised.exception.code)
        self.assertEqual(b"z\n", (self.destination / "floati/a.py").read_bytes())

    def test_uninstall_accepts_every_current_bundle_manifest_owned_path(self) -> None:
        """Re-gates uninstall whenever the install-owned manifest set changes."""
        repository = Path(__file__).resolve().parents[1]
        manifest = json.loads(
            (repository / "bundle-manifest.v0.json").read_text(encoding="utf-8")
        )

        rejected = [
            entry["path"]
            for entry in manifest["files"]
            if not _owned_tool_path(PurePosixPath(entry["path"]))
        ]

        self.assertEqual([], rejected)

    def test_uninstall_names_the_retained_wiring_journal(self) -> None:
        """Catches uninstall leaving the wiring journal unnamed on the receipt."""

        owned = self.install_file("scripts/floati", b"#!/bin/sh\n")
        self.write_manifest([owned])
        journal = self.destination / ".floati-install" / "wiring-journal.v1.jsonl"
        journal.write_text('{"v":1,"kind":"file"}\n', encoding="utf-8")

        result = UninstallWriter(self.destination).run()

        self.assertTrue(journal.is_file(), "wiring journal must outlive uninstall")
        self.assertIn(
            ".floati-install/wiring-journal.v1.jsonl",
            result["retained_records"],
        )
        self.assertNotIn(
            ".floati-install/wiring-journal.v1.jsonl",
            result["foreign_preserved"],
        )

    def test_readme_names_the_wiring_journal_as_a_surviving_record(self) -> None:
        """Catches README still treating the leftover journal as an unnamed exception."""

        readme = Path(__file__).resolve().parents[1].joinpath("README.md").read_text(
            encoding="utf-8"
        )
        self.assertIn(".floati-install/wiring-journal.v1.jsonl", readme)




class UninstallReceiptHomeFenceTests(unittest.TestCase):
    """HOME-1: the uninstall receipt is durable and never lands in $HOME.

    The 114 `~/floati-uninstalled-<ts>.json` strays (measured 21:1xZ) are
    fossils of the U2 tombstone writer (`TOMBSTONE_PREFIX`, Path.home(),
    9cb87558) that selftests exercised 08-22 → 08-28; the manifest-exact
    rewrite (c7515420) removed the writer and left NO durable receipt at
    all. The row's shape: --receipt-dir makes the receipt durable at an
    operator-declared absolute directory; without it nothing is written
    anywhere — least of all bare $HOME.
    """

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        # WD-2 Am.3: every CLI drive in this module runs with HOME pinned to
        # the scratch root, so the uninstall sweep can never enumerate or
        # touch the operator's real LaunchAgents from a test.
        home_patcher = patch.dict(os.environ, {"HOME": str(self.base)})
        home_patcher.start()
        self.addCleanup(home_patcher.stop)
        # Hermetic on every leg: the sweep's supervisor reader is injected,
        # so no test reaches the real launchctl or systemctl. It answers as
        # an unloaded label does (launchctl print 113, systemctl inactive 3)
        # and records each vector for the tests to assert.
        self.supervisor_calls = []

        def supervisor(argv):
            self.supervisor_calls.append(tuple(argv))
            code, said = (113, "") if argv[0] == "/bin/launchctl" else (3, "inactive\n")
            return subprocess.CompletedProcess(list(argv), code, said, "")

        runner_patcher = patch("floati.uninstall._default_supervisor_runner", supervisor)
        runner_patcher.start()
        self.addCleanup(runner_patcher.stop)
        self.destination = self.base / "install"
        self.destination.mkdir()
        (self.destination / "scripts").mkdir()
        entrypoint = self.destination / "scripts" / "floati"
        entrypoint.write_bytes(b"#!/bin/sh\n")
        (self.destination / ".floati-install").mkdir()
        metadata = self.destination / ".floati-install" / "manifest.v0.json"
        metadata.write_text(
            json.dumps(
                {
                    "schema_version": 0,
                    "source_ref": "refs/heads/main",
                    "source_sha": "a" * 40,
                    "files": [
                        {
                            "path": "scripts/floati",
                            "sha256": hashlib.sha256(b"#!/bin/sh\n").hexdigest(),
                        }
                    ],
                },
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    def test_control_a_real_shaped_home_plist_survives_the_cli(self) -> None:
        """WD-2 Am.3 control: the uninstall CLI, run from a test with HOME
        pinned to a scratch root, must never touch a home other than the
        pinned one. A real-shaped label is planted in an operator-shaped home
        that is NOT the pinned HOME and asserted to EXIST afterwards -
        survival is asserted, absence never is. NET-LAN-1b-ii Addendum B:
        the operator home is a scratch stand-in, so the test never writes the
        real ~/Library/LaunchAgents, and the injected supervisor reader must
        never be asked about it."""

        import plistlib
        import uuid as uuid_module

        digest = uuid_module.uuid4().hex + uuid_module.uuid4().hex
        digest = (digest[:64])
        label = f"com.landoclusters.floati.wake.{digest}"
        real_dir = self.base / "operator-home" / "Library" / "LaunchAgents"
        real_dir.mkdir(parents=True, exist_ok=True)
        planted = real_dir / f"{label}.plist"
        planted.write_bytes(
            plistlib.dumps(
                {
                    "Label": label,
                    "ProgramArguments": [
                        "/usr/bin/true", "wake", "daemon", "serve",
                        "--root", "/absolute/fleet",
                        "--as", "worker-a", "--harness", "cursor",
                        "--activation-epoch", "1",
                    ],
                }
            )
        )
        try:
            from floati.mcp import run_cli_artifact

            exit_code, artifact = run_cli_artifact(
                [
                    "uninstall",
                    "--destination", str(self.destination),
                    "--receipt-dir", str(self.base / "receipts"),
                ]
            )
            self.assertEqual(0, exit_code, artifact)
            self.assertEqual([], self.supervisor_calls)
        finally:
            self.assertTrue(
                planted.exists(),
                "the CLI sweep touched a home other than the pinned one: "
                f"{planted} was removed by a test run",
            )
            planted.unlink()


    def test_am4_the_sweep_proves_the_platform_supervisor_on_every_leg(self) -> None:
        """WD-2 Am.4 (replaces the Am.3 darwin-only companion): pinning HOME
        does not blind the sweep, and the stop proof is the platform's own
        road on EVERY leg - launchd on darwin (launchctl print, label never
        loaded) and a systemd user unit on Linux (systemctl is-active,
        inactive). No skip. NET-LAN-1b-ii Addendum B: the supervisor reader
        is injected on both legs, so the exact vector the sweep asks is
        asserted and no real launchctl or systemctl runs."""

        import plistlib
        import uuid as uuid_module

        scratch_home = self.base
        fleet = self.base / "fleet"
        FloatiRoot.open_direct_home(fleet, create=True)
        digest = uuid_module.uuid4().hex + uuid_module.uuid4().hex
        program = [
            str(self.destination / "scripts" / "floati"), "wake", "daemon", "serve",
            "--root", str(fleet),
            "--as", "worker-a", "--harness", "cursor",
            "--activation-epoch", "1",
        ]
        locator_patch = None
        if sys.platform == "darwin":
            label = f"com.landoclusters.floati.wake.{digest}"
            launch_agents = scratch_home / "Library" / "LaunchAgents"
            launch_agents.mkdir(parents=True, exist_ok=True)
            planted = launch_agents / f"{label}.plist"
            planted.write_bytes(
                plistlib.dumps({"Label": label, "ProgramArguments": program})
            )
        else:
            unit_name = f"floati-wake-{digest}.service"
            user_units = scratch_home / ".config" / "systemd" / "user"
            user_units.mkdir(parents=True, exist_ok=True)
            planted = user_units / unit_name
            quoted = " ".join(f'"{token}"' for token in program)
            planted.write_text(
                "[Unit]\nDescription=floati wake daemon\n\n"
                f"[Service]\nExecStart={quoted}\n",
                encoding="utf-8",
            )
            # The Linux CI leg has no user systemd bus to ask; the proof
            # road must still be constructible, so the stub systemctl
            # answers is-active with inactive (exit 3) - the same seam
            # test_wd_2 drives.
            stub = self.base / "host-bin" / "systemctl"
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_bytes(b"#!/bin/sh\nexit 3\n")
            stub.chmod(0o700)
            locator_patch = patch(
                "floati.uninstall._default_systemctl_locator",
                lambda: str(stub),
            )

        from floati.mcp import run_cli_artifact

        argv = [
            "uninstall",
            "--destination", str(self.destination),
            "--receipt-dir", str(self.base / "receipts"),
        ]
        if locator_patch is None:
            exit_code, artifact = run_cli_artifact(argv)
        else:
            with locator_patch:
                exit_code, artifact = run_cli_artifact(argv)
        self.assertEqual(0, exit_code, artifact)
        if sys.platform == "darwin":
            asked = ("/bin/launchctl", "print", f"gui/{os.getuid()}/{label}")
        else:
            asked = (str(stub), "--user", "is-active", unit_name)
        self.assertEqual([asked], self.supervisor_calls)
        self.assertFalse(planted.exists())
        removed = artifact["evidence"]["wake_daemons_removed"]
        self.assertEqual(1, len(removed), removed)
        receipt = Path(removed[0]["receipt"])
        self.assertTrue(receipt.exists(), receipt)

    def test_receipt_dir_writes_the_durable_receipt(self) -> None:
        """RED: --receipt-dir is unrecognized — no durable receipt exists."""

        from floati.mcp import run_cli_artifact

        receipts = self.base / "receipts"
        exit_code, artifact = run_cli_artifact(
            [
                "uninstall",
                "--destination", str(self.destination),
                "--receipt-dir", str(receipts),
            ]
        )
        self.assertEqual(0, exit_code, artifact)
        self.assertEqual("ok", artifact["status"])
        written = sorted(receipts.glob("floati-uninstalled-*.json"))
        self.assertEqual(1, len(written), receipts)
        payload = json.loads(written[0].read_text(encoding="utf-8"))
        self.assertEqual(1, payload["schema_version"])
        self.assertEqual("uninstall", payload["command"])
        self.assertEqual(str(self.destination.resolve()), payload["destination"])
        self.assertGreater(payload["removed_count"], 0)
        self.assertEqual(str(written[0]), artifact["evidence"]["receipt_written"])

    def _remove_with_receipt(self, receipts):
        from floati.mcp import run_cli_artifact
        return run_cli_artifact([
            "uninstall", "--destination", str(self.destination),
            "--receipt-dir", str(receipts),
        ])

    def test_probe_collision_never_changes_foreign_link_or_target(self):
        receipts = self.base / "receipts"
        receipts.mkdir()
        victim = self.base / "victim"
        victim.write_bytes(b"foreign bytes")
        probe = receipts / f".floati-receipt-probe-{os.getpid()}"
        probe.symlink_to(victim)
        (self.destination / "scripts/floati").write_bytes(b"changed")
        code, artifact = self._remove_with_receipt(receipts)
        self.assertEqual(20, code, artifact)
        self.assertEqual(b"foreign bytes", victim.read_bytes())
        self.assertTrue(probe.is_symlink())
        self.assertEqual([probe], list(receipts.iterdir()))

    def test_receipt_collisions_preserve_files_and_dangling_links(self):
        receipts = self.base / "receipts"
        receipts.mkdir()
        victim = self.base / "victim"
        victim.write_bytes(b"foreign bytes")
        first = receipts / "floati-uninstalled-FIXED.json"
        first.write_bytes(b"older receipt")
        second = receipts / "floati-uninstalled-FIXED-1.json"
        os.link(victim, second)
        third = receipts / "floati-uninstalled-FIXED-2.json"
        third.symlink_to(victim)
        dangling_target = self.base / "absent"
        fourth = receipts / "floati-uninstalled-FIXED-3.json"
        fourth.symlink_to(dangling_target)
        with patch("floati.uninstall.time.strftime", return_value="FIXED"):
            code, artifact = self._remove_with_receipt(receipts)
        self.assertEqual(0, code, artifact)
        self.assertEqual(b"older receipt", first.read_bytes())
        self.assertEqual(b"foreign bytes", victim.read_bytes())
        self.assertEqual(victim.stat().st_ino, second.stat().st_ino)
        self.assertTrue(third.is_symlink())
        self.assertTrue(fourth.is_symlink())
        self.assertFalse(dangling_target.exists())
        written = Path(artifact["evidence"]["receipt_written"])
        self.assertEqual("floati-uninstalled-FIXED-4.json", written.name)
        self.assertEqual(2, json.loads(written.read_text())["removed_count"])

    def test_directory_swap_cannot_redirect_receipt_after_preflight(self):
        receipts = self.base / "receipts"
        receipts.mkdir()
        moved = self.base / "original-receipts"
        foreign = self.base / "foreign"
        foreign.mkdir()
        real_run = UninstallWriter.run

        def swap_then_remove(writer):
            receipts.rename(moved)
            receipts.symlink_to(foreign, target_is_directory=True)
            return real_run(writer)

        with patch.object(UninstallWriter, "run", swap_then_remove):
            code, artifact = self._remove_with_receipt(receipts)
        self.assertIn(code, (0, 35), artifact)
        self.assertEqual([], list(foreign.iterdir()))
        self.assertEqual(1, len(list(moved.glob("floati-uninstalled-*.json"))))

    def test_receipt_replaced_during_fsync_is_preserved_and_degraded(self):
        receipts = self.base / "receipts"
        replaced = receipts / "floati-uninstalled-FIXED.json"
        original = self.base / "original-receipt"
        real_fsync = os.fsync

        def replace_receipt_then_sync(fd):
            if replaced.exists() and not original.exists():
                replaced.rename(original)
                replaced.write_bytes(b"foreign replacement")
            return real_fsync(fd)

        with patch("floati.uninstall.time.strftime", return_value="FIXED"), patch(
            "floati.uninstall.os.fsync", side_effect=replace_receipt_then_sync
        ):
            code, artifact = self._remove_with_receipt(receipts)
        self.assertEqual(35, code, artifact)
        self.assertEqual("degraded", artifact["status"])
        self.assertEqual(b"foreign replacement", replaced.read_bytes())
        self.assertEqual(2, json.loads(original.read_text())["removed_count"])
        self.assertFalse((self.destination / "scripts/floati").exists())

    def test_receipt_fsync_failure_after_removal_is_degraded(self):
        receipts = self.base / "receipts"
        real_fsync = os.fsync

        def fail_after_removal(fd):
            if not (self.destination / "scripts/floati").exists():
                raise OSError(errno.EIO, "injected receipt durability failure")
            return real_fsync(fd)

        with patch("floati.uninstall.os.fsync", side_effect=fail_after_removal):
            code, artifact = self._remove_with_receipt(receipts)
        self.assertEqual(35, code, artifact)
        self.assertEqual("degraded", artifact["status"])
        self.assertFalse((self.destination / "scripts/floati").exists())

    def test_exclusive_probe_collisions_preserve_every_existing_entry(self):
        for kind in ("regular", "symlink", "hardlink", "dangling"):
            with self.subTest(kind=kind):
                receipts = self.base / kind
                receipts.mkdir()
                victim = self.base / f"victim-{kind}"
                victim.write_bytes(b"foreign bytes")
                probe = receipts / f".floati-receipt-probe-{os.getpid()}-fixed"
                if kind == "regular":
                    probe.write_bytes(b"foreign bytes")
                elif kind == "symlink":
                    probe.symlink_to(victim)
                elif kind == "hardlink":
                    os.link(victim, probe)
                else:
                    probe.symlink_to(self.base / "absent")
                before = probe.lstat()
                with patch("floati.uninstall.secrets.token_hex", return_value="fixed"):
                    code, artifact = self._remove_with_receipt(receipts)
                self.assertEqual(20, code, artifact)
                self.assertEqual(before, probe.lstat())
                self.assertEqual(b"foreign bytes", victim.read_bytes())
                self.assertTrue((self.destination / "scripts/floati").exists())

    def test_receipt_write_failure_after_removal_is_degraded(self):
        receipts = self.base / "receipts"
        with patch("floati.uninstall.os.write", side_effect=OSError(errno.ENOSPC, "full")):
            code, artifact = self._remove_with_receipt(receipts)
        self.assertEqual(35, code, artifact)
        self.assertEqual("degraded", artifact["status"])
        self.assertFalse((self.destination / "scripts/floati").exists())

    def test_receipt_directory_expands_user_and_creates_parents(self):
        with patch.dict(os.environ, {"HOME": str(self.base)}):
            code, artifact = self._remove_with_receipt("~/receipts/nested")
        self.assertEqual(0, code, artifact)
        written = Path(artifact["evidence"]["receipt_written"])
        self.assertEqual(self.base / "receipts/nested", written.parent)
        self.assertEqual(2, json.loads(written.read_text())["removed_count"])

    def test_receipt_dir_must_be_absolute(self) -> None:
        """A receipt never lands relative to an ambient working directory."""

        from floati.mcp import run_cli_artifact

        exit_code, artifact = run_cli_artifact(
            [
                "uninstall",
                "--destination", str(self.destination),
                "--receipt-dir", "receipts/relative",
            ]
        )
        self.assertEqual(20, exit_code, artifact)
        self.assertEqual(
            "uninstall_receipt_dir_absolute_required", artifact["evidence"]["code"]
        )
        self.assertEqual([], sorted(self.base.rglob("floati-uninstalled-*.json")))

    def test_a_symlinked_receipt_dir_refuses_before_any_destructive_step(self) -> None:
        """HOME-1 Am.3 RED: the receipt-dir validation ran AFTER the
        destructive uninstall, so a refused removal had already deleted
        the destination - exit 20 with the mutation done, against
        ProtocolRefusal's own contract (refused BEFORE any mutation)."""

        from floati.mcp import run_cli_artifact

        real = self.base / "receipts-real"
        real.mkdir()
        symlinked = self.base / "receipts-link"
        symlinked.symlink_to(real)
        exit_code, artifact = run_cli_artifact(
            [
                "uninstall",
                "--destination", str(self.destination),
                "--receipt-dir", str(symlinked),
            ]
        )
        self.assertEqual(20, exit_code, artifact)
        self.assertEqual(
            "uninstall_receipt_dir_symlinked", artifact["evidence"]["code"]
        )
        self.assertTrue(
            (self.destination / "scripts" / "floati").is_file(),
            "the destination was destroyed before the refusal: "
            "ProtocolRefusal means refused BEFORE any mutation",
        )
        self.assertTrue(
            (self.destination / ".floati-install" / "manifest.v0.json").is_file(),
            "the install metadata must survive a refused removal",
        )

    def test_receipt_dir_with_dry_run_is_a_conflict(self) -> None:
        """A plan writes no receipt — the pair is refused, not ignored."""

        from floati.mcp import run_cli_artifact

        receipts = self.base / "receipts"
        exit_code, artifact = run_cli_artifact(
            [
                "uninstall",
                "--destination", str(self.destination),
                "--receipt-dir", str(receipts),
                "--dry-run",
            ]
        )
        self.assertEqual(20, exit_code, artifact)
        self.assertEqual(
            "uninstall_receipt_dir_dry_run_conflict", artifact["evidence"]["code"]
        )
        self.assertFalse(receipts.exists(), "a dry run created the receipt directory")

    def test_uninstall_writes_no_file_outside_the_destination(self) -> None:
        """The fence that failed for six days of selftests: $HOME gains
        no file. Watched here as a sibling directory that stands in for
        the operator's home; nothing outside the destination may appear.
        """

        home = self.base / "home"
        home.mkdir()
        marker = home / "floati-uninstalled-20260828T000000Z.json"
        marker.write_text("the fossil the owner had to delete\n", encoding="utf-8")
        before = sorted(str(path.relative_to(home)) for path in home.rglob("*"))

        result = UninstallWriter(self.destination).run()
        self.assertEqual(len(result["removal_receipts"]), result["removed_count"])

        after = sorted(str(path.relative_to(home)) for path in home.rglob("*"))
        self.assertEqual(before, after, "the uninstall created a file in HOME")
        self.assertEqual(
            "the fossil the owner had to delete\n",
            marker.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
