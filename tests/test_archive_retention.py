"""Native archive-retention gaps on the train-26 car; scratch roots only."""
from __future__ import annotations

import tests  # Pin HOME/XDG before importing product code.

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest import mock

from floati.archive_retention import REMOVAL_LEDGER
from floati.bus_epoch import roll_automatic_epoch, validate_epoch_receipt_archive, verify_epoch_archive
from floati.cli import main
from floati.epoch_carry import build_carry_plan
from floati.epoch_rotation import maintenance
from floati.events import EventLog
from floati.errors import IntegrityFailure
from floati.framing import decode_frames
from floati.registry import Registry
from floati.root import FloatiRoot
from tests.temp_roots import REAL_TEMP_ROOT


class ArchiveRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        for node in ("sender", "recipient"):
            Registry(self.root).register(node, "Codex")
        self.messages = [self.send("one"), self.send("two")]
        def planner(root, old):
            carry = build_carry_plan(root, old)
            return carry.live_payloads, {
                "trigger": "send", "policy": {"max_bytes": 1, "max_age_days": 7,
                    "source": "operator_declared"},
                "observed_bytes": next(len(raw) for name, _plane, raw in old if name == "events.jsonl"),
                "observed_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "epoch_started_at": None, "due_reasons": ["bytes"],
            }
        # Exercise the existing core transaction directly, before the separate
        # activity-boundary retention pass; preserve its exact legacy verifier.
        roll_automatic_epoch(self.root, actor="sender", planner=planner)
        self.receipt = decode_frames((self.root.path / "events.jsonl").read_bytes())[0]
        self.assertEqual(self.receipt["kind"], "bus_epoch_roll_receipt")
        self.archive = validate_epoch_receipt_archive(self.root, self.receipt)
        self.expected = {path.relative_to(self.archive).as_posix(): path.read_bytes()
                         for path in self.archive.rglob("*") if path.is_file()}
        self.assertTrue(self.expected, "the fixture must produce a real native archive")
        self.assertEqual(verify_epoch_archive(self.archive)["archive_sha256"],
                         self.receipt["archive_sha256"])

    def send(self, key):
        return EventLog(self.root).send("sender", "recipient", "floati", "a" * 40,
            "AGENTS.md", "scratch archive fixture " + key, idempotency_key=key)

    def assert_live_mail(self):
        self.assertEqual(EventLog(self.root).unacked_ids("recipient"),
                         [message["id"] for message in self.messages])

    def backup(self, destination, command="floati backup DIR --root ROOT --epoch EPOCH_ID"):
        values = {"DIR": str(destination), "ROOT": str(self.root.path),
                  "EPOCH_ID": self.receipt["epoch_id"]}
        program, verb, *args = command.split()
        self.assertEqual((program, verb), ("floati", "backup"))
        self.assertCountEqual(args, ["DIR", "--root", "ROOT", "--epoch", "EPOCH_ID"])
        output, diagnostic = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(diagnostic):
            try:
                code = main([verb, *(values.get(arg, arg) for arg in args)])
            except SystemExit as failure:
                code = failure.code
        return code, output.getvalue(), diagnostic.getvalue()

    def test_backup_retained_epoch_exports_exact_selected_bytes(self):
        self.assert_live_mail()
        self.assertEqual(self.expected["events.jsonl"].count(b'"kind":"message_envelope"'), 2)
        destination = self.base / "exact epoch backup with spaces"
        code, output, diagnostic = self.backup(destination)
        self.assertEqual(code, 0,
            "retained epoch backup is unavailable: " + (output + diagnostic)[-700:])
        artifact = json.loads(output)
        self.assertEqual(artifact["status"], "ok")
        for relative, payload in self.expected.items():
            self.assertEqual((destination / relative).read_bytes(), payload)
        self.assert_live_mail()

    def test_backup_refuses_changed_archive_bytes(self):
        member = self.archive / "events.jsonl"
        damaged = member.read_bytes().replace(b"fixture one", b"fixture 1st")
        self.assertNotEqual(damaged, self.expected["events.jsonl"])
        member.write_bytes(damaged)
        destination = self.base / "unverified-backup"

        code, output, _diagnostic = self.backup(destination)

        self.assertEqual(code, 33, output)
        self.assertEqual(json.loads(output)["evidence"]["code"], "epoch_receipt_archive_invalid")
        self.assertFalse(destination.exists())

    def test_backup_respects_destination_boundary_during_publication(self):
        for scenario in ("existing", "redirected"):
            with self.subTest(scenario=scenario):
                parent = self.base / scenario
                parent.mkdir()
                destination = parent / "backup"
                moved = parent.with_name(parent.name + "-moved")
                mkdir = os.mkdir
                path_mkdir = Path.mkdir
                raced = False

                def mkdir_and_race(path, *args, **kwargs):
                    nonlocal raced
                    result = mkdir(path, *args, **kwargs)
                    if Path(path).name == "backup.partial" and not raced:
                        raced = True
                        if scenario == "existing":
                            destination.mkdir()
                        else:
                            parent.rename(moved)
                            parent.symlink_to(self.root.path, target_is_directory=True)
                    return result

                with mock.patch("os.mkdir", side_effect=mkdir_and_race), mock.patch.object(
                    Path, "mkdir", autospec=True,
                    side_effect=lambda path, *args, **kwargs: (
                        mkdir_and_race(path, *args) if path == destination.with_suffix(".partial") and not kwargs
                        else path_mkdir(path, *args, **kwargs)
                    ),
                ):
                    try:
                        code, output, _diagnostic = self.backup(destination)
                    except OSError as exc:
                        self.fail(f"backup emitted an untyped publication failure: {exc}")

                self.assertTrue(raced)
                self.assertEqual(code, 20, output)
                self.assertEqual(json.loads(output)["evidence"]["code"], "archive_backup_refused")
                if scenario == "existing":
                    self.assertEqual(list(destination.iterdir()), [])
                else:
                    self.assertFalse((self.root.path / "backup").exists())
                self.assertFalse(((moved if scenario == "redirected" else parent) / "backup.partial").exists())
                self.assertFalse((self.root.path / "backup.partial").exists())

    def test_relocated_root_retains_receipt_bound_archives_without_rewriting_history(self):
        from floati.archive_retention import _owned_archive

        original_events = (self.root.path / "events.jsonl").read_bytes()
        relocated = self.base / "restored" / self.root.path.name
        shutil.copytree(self.root.path, relocated)
        moved = FloatiRoot.open_direct_home(relocated)
        archive = moved.path / self.archive.name
        for representation in ("directory", "container"):
            with self.subTest(representation=representation):
                try:
                    maintenance(moved, actor="sender", trigger="send")
                    bound = validate_epoch_receipt_archive(moved, self.receipt)
                except IntegrityFailure as refused:
                    self.fail("relocated receipt-bearing archive must remain usable: " + refused.code)
                self.assertEqual(bound, archive)
                self.assertEqual(EventLog(moved).unacked_ids("recipient"),
                                 [message["id"] for message in self.messages])
                self.assertTrue(archive.is_file())
                self.assertEqual((moved.path / "events.jsonl").read_bytes(), original_events)
                self.assertEqual((self.root.path / "events.jsonl").read_bytes(), original_events)
        # The original path must not be used even while another copy exists.
        self.archive.rename(self.base / "offline-original-archive")
        from floati.archive_backup import export_epoch
        destination = self.base / "relocated-backup"
        try:
            status, _evidence, code = export_epoch(moved, self.receipt["epoch_id"], destination)
        except IntegrityFailure as refused:
            self.fail("backup must access only the selected root: " + refused.code)
        self.assertEqual((status, code), ("ok", 0))
        for relative, raw in self.expected.items():
            self.assertEqual((destination / relative).read_bytes(), raw)
        for invalid in (
                str(self.base / "other-fleet" / archive.name),
                str(self.root.path / "nested" / archive.name),
                str(self.root.path / ".." / self.root.path.name / archive.name),
                str(self.root.path / "archive-wrong-0000"),
                archive.name):
            receipt = dict(self.receipt, archive_path=invalid)
            for resolve, code in ((validate_epoch_receipt_archive, "epoch_receipt_archive_invalid"),
                                  (_owned_archive, "epoch_archive_retention_invalid")):
                with self.subTest(invalid=invalid, code=code):
                    with self.assertRaises(IntegrityFailure) as refused:
                        resolve(moved, receipt)
                    self.assertEqual(refused.exception.code, code)
        archive.unlink()
        archive.symlink_to(self.base / "offline-original-archive", target_is_directory=True)
        with self.assertRaises(IntegrityFailure) as refused:
            _owned_archive(moved, self.receipt)
        self.assertEqual(refused.exception.code, "epoch_archive_retention_invalid")

    def expire(self):
        rolled_at = datetime.fromisoformat(self.receipt["timestamp"].replace("Z", "+00:00"))
        future = rolled_at + timedelta(days=30, seconds=1)
        class FutureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromisoformat(future.isoformat()).astimezone(tz)
        with mock.patch("floati.epoch_rotation.datetime", FutureClock):
            maintenance(self.root, actor="sender", trigger="send")

    def test_expiry_reconciles_receipt_after_interrupted_unlink(self):
        unlink = os.unlink

        def interrupted(path, *args, **kwargs):
            if path == self.archive:
                raise PermissionError("fixture interruption")
            return unlink(path, *args, **kwargs)

        with mock.patch("floati.archive_retention.os.unlink", side_effect=interrupted):
            with self.assertRaises((OSError, IntegrityFailure)):
                self.expire()
        ledger = self.root.path / REMOVAL_LEDGER
        testimony = ledger.read_bytes()
        self.assertEqual(len(decode_frames(testimony)), 1)
        self.assertTrue(self.archive.is_file())

        self.expire()

        self.assertFalse(self.archive.exists(), "receipt stranded a still-retained payload")
        self.assertEqual(ledger.read_bytes(), testimony)
        self.assert_live_mail()

    def test_expiry_removes_payload_only_after_live_mail_remains_independent(self):
        self.expire()
        self.assert_live_mail()
        self.assertFalse(self.archive.exists(),
            "native maintenance retained the default-expired epoch payload after 30 days")
        self.assertEqual(self.backup(self.base / "expired backup")[0], 32,
                         "removed epoch backup must return typed no_result")

    def test_published_archive_policy_and_backup(self):
        from floati.archive_retention_policy import read_archive_policy, retention_decision
        from floati.helptext import help_for
        from floati.readme_claims import readme_claim_census, readme_claim_findings

        repo = Path(__file__).resolve().parents[1]
        pages = {name: (repo / name).read_text(encoding="utf-8")
                 for name in ("README.md", "docs/AGENT-OPERATIONS.md")}
        for topic in ("epoch", "epoch roll", "backup"):
            pages[topic] = help_for([*topic.split(), "--help"]).split("OPERATION NOTES\n")[1].split("EXIT STATUS")[0]

        default = read_archive_policy(self.root)
        self.assertFalse(default["keep_forever"])
        rolled = datetime.fromisoformat(self.receipt["timestamp"].replace("Z", "+00:00"))
        policy = self.root.path / "state/archive-policy.json"
        commands = []
        for name, page in pages.items():
            with self.subTest(surface=name):
                visible = re.sub(r"<!--.*?-->", "", page, flags=re.S).replace("`", "")
                visible = re.sub(r"\[([^]]+)\]\([^)]+\)", r"\1", visible)
                visible = " ".join(visible.split())
                denial = re.search(r"(?i)\bnothing (?:is |gets )?deleted\b|\bno (?:compression or )?expiry\b"
                                   r"|\barchives? never expir\w*", visible)
                self.assertIsNone(denial, "unconditional retention contradicts receipted removal")
                claim = re.search(r"(?i)\bdefault\b[^.]*\barchives? (?:expir\w*|become eligible for removal) "
                                  r"(\d+) days? (?:after|from) (?:the )?roll\b", visible)
                self.assertIsNotNone(claim, "missing default archive lifetime measured from roll")
                cutoff = rolled + timedelta(days=int(claim[1]))
                self.assertFalse(retention_decision(self.receipt, default, cutoff - timedelta(microseconds=1))["expired"])
                self.assertTrue(retention_decision(self.receipt, default, cutoff)["expired"])
                if name == "README.md":
                    claims = [c for c in readme_claim_census(repo) if "tests/test_archive_retention_policy.py" in c["text"]]
                    self.assertTrue(any(c["linked"] and claim[1] + " days" in c["text"] for c in claims))
                    self.assertEqual(readme_claim_findings(repo), [])

                guidance = visible[claim.end():][:600]
                self.assertRegex(guidance, r"(?i)maintenance[^.]*receipt[^.]*before (?:remov|delet)")
                self.assertRegex(guidance, r"(?i)pending (?:mail|messages) (?:survive|remain)")
                self.assertRegex(guidance, r"(?i)removal[^.]*backup[^.]*\bno_result\b")
                self.assertIn("ROOT/state/archive-policy.json", guidance)
                example = re.search(r'\{[^{}]*"keep_forever"[^{}]*\}', guidance)
                self.assertIsNotNone(example)
                policy.write_text(example[0], encoding="utf-8")
                try:
                    self.assertTrue(read_archive_policy(self.root)["keep_forever"])
                    self.expire()
                    self.assertTrue(self.archive.is_file())
                    self.assertFalse((self.root.path / REMOVAL_LEDGER).exists())
                finally:
                    policy.unlink()
                backup = re.search(r"(?i)before expir\w*[^.]*?(floati backup [^.]+)\.", guidance)
                self.assertIsNotNone(backup)
                dest = self.base / f"backup {len(commands)}"
                self.assertEqual(self.backup(dest, backup[1])[0], 0)
                for relative, payload in self.expected.items():
                    self.assertEqual((dest / relative).read_bytes(), payload)
                commands.append(backup[1])

        self.expire()
        self.assert_live_mail()
        self.assertFalse(self.archive.exists())
        self.assertEqual(decode_frames((self.root.path / REMOVAL_LEDGER).read_bytes())[0]["epoch_id"],
                         self.receipt["epoch_id"])
        for command in commands:
            code, output, _ = self.backup(self.base / "expired", command)
            self.assertEqual((code, json.loads(output)["status"]), (32, "no_result"))


if __name__ == "__main__":
    unittest.main()
