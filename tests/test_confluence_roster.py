"""The optional v2 roster preserves evidence ages and the legacy contract."""

from __future__ import annotations

import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from floati.confluence import ConfluenceGrantLedger, materialize_bundle
from floati.presence import PresenceService
from floati.registry import Registry
from floati.root import FloatiRoot
from floati.errors import FloatiError
from tests.schema_validation import SchemaValidationError, validate_json_schema
from tests.temp_roots import REAL_TEMP_ROOT


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "schemas/v0/receipts-read-bundle-v2.schema.json"
FIXTURES = ROOT / "tests/fixtures/confluence/roster"
CELLS = {"owner", "harness", "repository_branch", "activity", "current_action", "liveness"}
RECEIPTS_READER = "Puddle Sources/PuddleFleetObservation/FleetReceiptsReader.swift"
RECORD_IDENTITY = {"schema_version", "kind", "id", "tenant_id", "timestamp"}
ACK_LEASE_FIELDS = {"node_lease_id", "node_lease_state_at_ack", "node_lease_expires_at"}
SKIPPED_KINDS = {
    "delivered_unpresented": "delivery",
    "work_item": "work",
    "work_transition": "transition",
    "denial_receipt": "denial",
    "worker_receipt": "worker-receipt",
    "worker_refusal": "worker-refusal",
}


class ConfluenceRosterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.root = FloatiRoot.open_direct_home(self.base / "fleet", create=True)
        Registry(self.root).register("builder-a", "Codex")
        Registry(self.root).register("builder-b", "Claude")
        Registry(self.root).register("retired-builder", "Codex")
        Registry(self.root).retire("retired-builder")
        ConfluenceGrantLedger(self.root).grant("puddle", "roster-grant")

    def bundle(self, version=2):
        output = self.base / "bundle.json"
        materialize_bundle(self.root, consumer="puddle", out=output, version=version)
        return json.loads(output.read_text(encoding="utf-8"))

    def cli(self, *arguments, expected_code=0):
        return self.cli_artifact(*arguments, expected_code=expected_code)["evidence"]

    def cli_artifact(self, *arguments, expected_code=0):
        from floati.cli import main

        output = io.StringIO()
        with redirect_stdout(output):
            code = main([*arguments, "--root", str(self.root.path)])
        artifact = json.loads(output.getvalue())
        self.assertEqual(expected_code, code, artifact)
        return artifact

    def assign_builder_role(self):
        return self.cli("node", "role", "--node", "builder-a", "--template", "builder",
                        "--answer", "repo=floati", "--answer", "never_touch=foreign-bus",
                        "--answer", "reports_to=builder-b")["records"][0]

    def test_v3_publishes_recorded_roles_and_explicit_absence(self):
        self.assign_builder_role()
        document = self.bundle(version=3)
        rows = {row["node_id"]: row for row in document["roster"]}
        self.assertEqual("builder", rows["builder-a"]["role"])
        self.assertEqual("Codex", rows["builder-a"]["harness"]["value"])
        self.assertIsNone(rows["builder-b"]["role"])
        validate_json_schema(document, ROOT / "schemas/v3/receipts-read-bundle.schema.json")
        self.assertTrue(all("role" not in row for row in self.bundle()["roster"]))

    def test_clear_role_receipt_replays_and_roster_reflects_reassignment(self):
        assigned = self.assign_builder_role()
        clear = ("node", "role-clear", "--node", "builder-a", "--idempotency-key", "clear-builder")
        receipt = self.cli(*clear)["receipt"]
        self.assertEqual(assigned["id"], receipt["predecessor_role_record_id"])
        self.assertIsNone(self.bundle(version=3)["roster"][0]["role"])
        refused = self.cli("node", "role-clear", "--node", "builder-a",
                           "--idempotency-key", "already-clear", expected_code=20)
        self.assertEqual("role_assignment_missing", refused["code"])
        reassigned = self.assign_builder_role()
        self.assertEqual(receipt["id"], reassigned["predecessor_role_record_id"])
        self.assertEqual(receipt, self.cli(*clear)["receipt"])
        refused = self.cli("node", "role-clear", "--node", "builder-b",
                           "--idempotency-key", "clear-builder", expected_code=20)
        self.assertEqual("idempotency_conflict", refused["code"])
        self.assertEqual("builder", self.bundle(version=3)["roster"][0]["role"])
        validate_json_schema(receipt, ROOT / "schemas/v1/registry-role-record.schema.json")

    def test_declared_routes_add_remove_and_replay_as_local_receipts(self):
        for flag, code in (("--from", "from_node_invalid"), ("--to", "to_node_invalid")):
            with self.subTest(flag=flag):
                endpoints = {"--from": "builder-a", "--to": "builder-b"}
                endpoints[flag] = "invalid node"
                refused = self.cli("net", "route", "add",
                                   "--from", endpoints["--from"], "--to", endpoints["--to"],
                                   "--idempotency-key", "invalid-endpoint", expected_code=20)
                self.assertEqual(code, refused["code"])
        endpoints = ("--from", "builder-a", "--to", "builder-b")
        add = ("net", "route", "add", *endpoints, "--idempotency-key", "add-route")
        remove = ("net", "route", "remove", *endpoints, "--idempotency-key", "remove-route")
        added = self.cli(*add)["receipt"]
        route_list = self.cli_artifact("net", "route", "list")
        reader = "Puddle App/FleetDesignView.swift (net route list stdout)"
        self.assertIs(type(route_list["artifact_version"]), int, reader)
        self.assertEqual((0, "net"), (route_list["artifact_version"], route_list["command"]), reader)
        routes = route_list["evidence"]["routes"]
        self.assertEqual(1, len(routes), reader)
        route, = routes
        self.assertIs(type(route["schema_version"]), int, reader)
        self.assertEqual((1, "declared_route_receipt"), (route["schema_version"], route["kind"]),
                         reader)
        self.assertEqual([added], routes)
        refused = self.cli("net", "route", "remove", *endpoints,
                           "--idempotency-key", "add-route", expected_code=20)
        self.assertEqual("idempotency_conflict", refused["code"])
        removed = self.cli(*remove)["receipt"]
        self.assertNotEqual(added["id"], removed["id"])
        self.assertEqual([], self.cli("net", "route", "list")["routes"])
        self.assertEqual(added, self.cli(*add)["receipt"])
        self.assertEqual([], self.cli("net", "route", "list")["routes"])
        for receipt in (added, removed):
            validate_json_schema(receipt, ROOT / "schemas/v1/declared-route-receipt.schema.json")
        refused = self.cli("net", "route", "add", "--from", "builder-a",
                           "--to", "retired-builder", "--idempotency-key", "retired-route",
                           expected_code=20)
        self.assertEqual("unknown_node", refused["code"])
        self.cli("net", "route", "add", "--from", "builder-b", "--to", "builder-a",
                 "--idempotency-key", "reverse-route")
        Registry(self.root).retire("builder-b")
        self.assertEqual([], self.cli("net", "route", "list")["routes"])

    def test_bundle_exports_active_roster_cells_with_stamps_and_ages(self):
        document = self.bundle()
        rows = document["roster"]
        self.assertEqual(["builder-a", "builder-b"], [row["node_id"] for row in rows])
        for row in rows:
            self.assertEqual(CELLS, set(row) - {"node_id"})
            for name in CELLS:
                cell = row[name]
                self.assertIn(cell["stamp"], {"MEASURED", "DERIVED", "ESTIMATE", "UNKNOWN"})
                self.assertIn("observed_at", cell)
                self.assertIn("age_seconds", cell)
            self.assertEqual("MEASURED", row["harness"]["stamp"])
            self.assertGreaterEqual(row["harness"]["age_seconds"], 0)
            self.assertEqual("UNKNOWN", row["owner"]["stamp"])
            self.assertIsNone(row["owner"]["age_seconds"])
        validate_json_schema(document, SCHEMA)

    def test_written_receipt_records_match_puddle_reader(self):
        from floati.addressing import recipient_preview
        from floati.codex_wait_contract import CodexWaitConsentLedger, resolve_participant
        from floati.cursor import SparseCursor
        from floati.errors import ProtocolRefusal
        from floati.events import EventLog
        from floati.ids import uuid7_hex
        from floati.jsonl import append_record
        from floati.persons import Persons
        from floati.planes import AuthorityGrantStore
        from floati.stop_hold import StopHoldLedger
        from floati.work import WorkLog
        from floati.workers import WorkerReceipts, WorkerRefusals
        from tests.cursor_invocation_fixture import CursorInvocationFixture

        reader = RECEIPTS_READER
        sender, recipient = "builder-b", "builder-a"
        fixture = CursorInvocationFixture(self, root=self.root, node=recipient, harness="Codex")
        binding = resolve_participant(self.root.path, fixture.workspace).binding
        consent = CodexWaitConsentLedger(self.root).require_armed(binding)
        now = datetime.now(timezone.utc)
        hold = StopHoldLedger(self.root).start(binding, consent, fixture.session,
            started_at=now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            deadline_seconds=consent["wait_deadline_seconds"])

        events = EventLog(self.root)
        coordinates = (sender, recipient, "floati", "a" * 40, "docs/x.md")
        message = events.send(*coordinates, "present", idempotency_key="puddle-present")
        peer_reader = "Puddle Sources/PuddleCore/FloatiDispatchReader.swift (events.jsonl)"
        peer, = (row for row in events.event_records() if row["id"] == message["id"])
        self.assertIs(type(peer["schema_version"]), int, peer_reader)
        self.assertEqual((0, "message_envelope"),
                         (peer["schema_version"], peer["kind"]), peer_reader)
        _, delivery = events.present(recipient)
        self.assertEqual("delivery_receipt", delivery["kind"], reader)
        ack = SparseCursor(self.root).ack(recipient, [message["id"]], acting_session_id=fixture.session)
        # The current writer always emits v1. Replay a legacy ACK through the real
        # ledger writer and export using the current receipt's identity and payload.
        legacy_ack = {key: value for key, value in ack.items()
                      if key not in ACK_LEASE_FIELDS | {"acting_session_id"}}
        legacy_ack.update(schema_version=0, id="ack-" + uuid7_hex())
        append_record(self.root, f"receipts/acks/{recipient}.jsonl", legacy_ack,
                      allowed_kinds={"ack_receipt"})
        StopHoldLedger(self.root).close(hold, timestamp=datetime.now(timezone.utc).isoformat(
            timespec="milliseconds").replace("+00:00", "Z"))
        with self.assertRaisesRegex(ProtocolRefusal, "idempotency_conflict"):
            events.send(*coordinates, "conflicting", idempotency_key="puddle-present")

        Persons(self.root).record(recipient, "reviewer")
        for address in ("everyone", "person:reviewer"):
            events.send(*coordinates, address, message_class="fyi",
                address_preview=recipient_preview(self.root, sender, address))
        _, unpresented = events.present(recipient)
        self.assertEqual("delivered_unpresented", unpresented["kind"], reader)
        self.publish_bridge_deliveries(events, sender, recipient)

        session = "worker-" + uuid7_hex()
        retracted = events.send(*coordinates, "retract", worker_session_id=session)
        events.retract(retracted["id"], worker_session_id=session, reason="sent_in_error", author=sender)
        work = WorkLog(self.root)
        artifact = {"repo": "floati", "sha": "a" * 40, "doc": "docs/x.md"}
        item = work.add("puddle receipt fixture", recipient, [artifact], now=now)
        AuthorityGrantStore(self.root).grant_exact("work-claims", recipient, 1, now)
        work.claim(item["id"], recipient, "work-claims", 1, now=now)
        WorkerReceipts(self.root).append(session, item["id"], recipient, "codex", "claim", None, [], now=now)
        WorkerRefusals(self.root).append(sender, "codex", None, "worker_adapter_absent", now=now)

        consumed = {("delivery_receipt", 0), ("delivery_receipt", 1), ("ack_receipt", 0),
                    ("ack_receipt", 1), ("message_envelope", 0), ("message_retracted", 0)}
        for version in (1, 2, 3):
            with self.subTest(bundle_version=version):
                bundle = self.bundle(version)
                self.assertEqual(("receipts_read_bundle", version),
                                 (bundle["kind"], bundle["schema_version"]), reader)
                observed = set()
                skipped = set()
                delivery_shapes = set()
                preview_addresses = set()
                for entry in bundle["entries"]:
                    self.assertSetEqual(set(entry), {"sequence", "source", "source_ordinal", "record"},
                                        reader)
                    record = entry["record"]
                    coordinate = record["kind"], record["schema_version"]
                    with self.subTest(record=coordinate):
                        self.assert_puddle_receipt_record(record, bundle["tenant_id"], version)
                        if record["kind"] in SKIPPED_KINDS:
                            skipped.add(record["kind"])
                        else:
                            observed.add(coordinate)
                        if record["kind"] == "delivery_receipt":
                            delivery_shapes.add((record["schema_version"], "bridge_publication" in record))
                        if "address_preview" in record:
                            self.assertEqual("fyi", record["message_class"], reader)
                            preview_addresses.add(record["address_preview"]["address"])
                expected = consumed
                if version == 1:
                    expected = expected - {("message_envelope", 0), ("message_retracted", 0)}
                self.assertSetEqual(observed, expected, reader)
                self.assertSetEqual(skipped, set(SKIPPED_KINDS), reader)
                self.assertSetEqual(delivery_shapes, {(0, False), (0, True), (1, True)}, reader)
                self.assertSetEqual(preview_addresses, set() if version == 1 else {"everyone", "person:reviewer"}, reader)
                if version == 2:
                    self.assert_puddle_receipt_drift_is_detected(bundle)

    def publish_bridge_deliveries(self, events, recipient, sender):
        from floati.bridge_publication import BridgePublication
        from floati.claude_inbox import capture_session
        from floati.cursor import SparseCursor
        from tests.cursor_invocation_fixture import CursorInvocationFixture

        fixture = CursorInvocationFixture(self, root=self.root, node=recipient, harness="Claude")
        previous = Path.cwd()
        try:
            os.chdir(fixture.workspace)
            for version in (0, 1):
                if version == 1:
                    with mock.patch.dict(os.environ, {"CLAUDE_CODE_MESSAGING_SOCKET": ""}):
                        capture_session(self.root.path, recipient, fixture.workspace, fixture.session,
                                        {"hook_event_name": "SessionStart"})
                message = events.send(sender, recipient, "floati", "a" * 40, "docs/x.md",
                                      "publish", idempotency_key=f"bridge-{version}")
                bridge = BridgePublication(self.root.path, recipient, fixture.workspace, fixture.session)
                with bridge.capture():
                    messages, pending_receipt = events.present(recipient)
                self.assertIsNone(pending_receipt, RECEIPTS_READER)
                output = json.dumps({"decision": "block", "reason": message["id"]})
                receipt = bridge.publish(messages, output, io.StringIO())
                self.assertEqual(version, receipt["schema_version"], RECEIPTS_READER)
                SparseCursor(self.root).ack(recipient, [message["id"]], acting_session_id=fixture.session)
        finally:
            os.chdir(previous)

    def assert_puddle_receipt_record(self, record, tenant, bundle_version):
        reader = RECEIPTS_READER
        kind, version = record["kind"], record["schema_version"]
        self.assertIs(type(version), int, reader)
        self.assertGreaterEqual(version, 0, reader)
        self.assertEqual(tenant, record["tenant_id"], reader)
        if kind in SKIPPED_KINDS:
            # Counted kinds admit future versions and payloads with valid common identity.
            self.assertRegex(record["id"], rf"^{SKIPPED_KINDS[kind]}-[0-9a-f]{{12}}7[0-9a-f]{{3}}[89ab][0-9a-f]{{15}}$", reader)
            self.assertRegex(record["timestamp"],
                             r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$", reader)
            datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00"))
            return

        fields = {
            ("message_envelope", 0): "sender recipient repo sha doc note idempotency_key",
            ("message_retracted", 0): "retracted_message_id worker_session_id reason author",
            ("delivery_receipt", 0): "recipient item_ids presentation_count",
            ("delivery_receipt", 1): "recipient item_ids presentation_count claude_inbox",
            ("ack_receipt", 0): "recipient item_ids",
            ("ack_receipt", 1): "recipient acting_session_id item_ids",
        }
        self.assertIn((kind, version), fields, reader)
        required = RECORD_IDENTITY | set(fields[kind, version].split())
        optional = set()
        if kind == "message_envelope":
            optional = {"reply_to", "worker_session_id", "attempt_binding", "message_class", "address_preview"}
        elif kind == "delivery_receipt":
            optional = {"bridge_publication"}
        elif (kind, version) == ("ack_receipt", 1):
            if bundle_version == 1 or ACK_LEASE_FIELDS.intersection(record):
                required |= ACK_LEASE_FIELDS
        self.assertSetEqual(set(record) - optional, required, reader)

        if "message_class" in record:
            self.assertIn(record["message_class"], {"normal", "fyi"}, reader)
        if "address_preview" in record:
            preview = record["address_preview"]
            keys = {"preview_version", "tenant_id", "sender", "address", "recipients", "digest"}
            if preview["address"].startswith("person:"):
                keys.add("person_source_digest")
            self.assertSetEqual(set(preview), keys, reader)
            self.assertIs(type(preview["preview_version"]), int, reader)
            self.assertEqual(1, preview["preview_version"], reader)
        binding = record.get("attempt_binding")
        if isinstance(binding, dict):
            self.assertSetEqual(set(binding), {"attempt_id", "claim_id", "lease_id", "worker_session_id"}, reader)
        if "bridge_publication" in record:
            proof = record["bridge_publication"]
            self.assertSetEqual(set(proof), {"invocation_id", "acting_session_id", "workspace", "output_digest"}, reader)
        if "claude_inbox" in record:
            diagnostic = record["claude_inbox"]
            self.assertSetEqual(set(diagnostic), {"acting_session_id", "policy_source", "fallbacks"}, reader)
            self.assertEqual("readable_settings_files", diagnostic["policy_source"], reader)
            if "bridge_publication" in record:
                self.assertEqual(record["bridge_publication"]["acting_session_id"], diagnostic["acting_session_id"], reader)
            self.assertTrue(diagnostic["fallbacks"], reader)
            for fallback in diagnostic["fallbacks"]:
                self.assertSetEqual(set(fallback), {"item_id", "code"}, reader)
                self.assertIn(fallback["code"], {
                    "claude_inbox_unavailable", "claude_inbox_held", "claude_inbox_refused",
                    "claude_inbox_unverified_version", "claude_inbox_unconfirmed",
                }, reader)

    def assert_puddle_receipt_drift_is_detected(self, bundle):
        tenant, version = bundle["tenant_id"], bundle["schema_version"]
        for entry in bundle["entries"]:
            record = entry["record"]
            kind = record["kind"]
            if kind in SKIPPED_KINDS:
                tolerant = {**record, "schema_version": 12, "extra_payload": True}
                self.assert_puddle_receipt_record(tolerant, tenant, version)
                mutations = [((), "tenant_id", "foreign-tenant"), ((), "id", "wrong-prefix"),
                             ((), "timestamp", "not-a-timestamp"), ((), "schema_version", -1),
                             ((), "kind", "new_producer_kind")]
            else:
                mutations = [((), "extra_record_key", True)]
            if "address_preview" in record:
                mutations.extend([
                    ((), "message_class", "future_message_class"),
                    (("address_preview",), "extra_preview_key", True),
                    (("address_preview",), "preview_version", 2),
                ])
            if "bridge_publication" in record:
                mutations.append((("bridge_publication",), "extra_bridge_key", True))
            if "claude_inbox" in record:
                mutations.extend([
                    (("claude_inbox",), "extra_inbox_key", True),
                    (("claude_inbox", "fallbacks", 0), "extra_fallback_key", True),
                ])
            for path, field, value in mutations:
                with self.subTest(kind=kind, record_version=record["schema_version"], path=path, field=field):
                    changed = copy.deepcopy(record)
                    target = changed
                    for component in path:
                        target = target[component]
                    target[field] = value
                    with self.assertRaisesRegex(AssertionError, r"FleetReceiptsReader\.swift"):
                        self.assert_puddle_receipt_record(changed, tenant, version)

    def test_written_roster_and_load_hold_shapes_match_puddle_reader(self):
        reader = "Puddle Sources/PuddleFleetObservation/FleetReceiptsReader.swift"
        cells = {"owner", "harness", "repository_branch", "activity", "current_action", "liveness"}
        cell_fields = {"stamp", "value", "observed_at", "age_seconds"}
        reported = datetime.now(timezone.utc) - timedelta(seconds=300)
        PresenceService(self.root).report_self("builder-a", ttl_seconds=60, now=reported)
        for version in (2, 3):
            with self.subTest(bundle_version=version):
                bundle = self.bundle(version=version)
                with self.subTest(object="load_hold"):
                    hold = bundle["fleet_state"]["load_hold"]
                    self.assertSetEqual(set(hold),
                        {"schema_version", "state", "observed_at", "valid_until"}, reader)
                    self.assertIs(type(hold["schema_version"]), int, reader)
                    self.assertEqual(1, hold["schema_version"], reader)
                    self.assertIn(hold["state"], {"none", "active"}, reader)
                self.assertEqual(["builder-a", "builder-b"], [row["node_id"] for row in bundle["roster"]])
                for row in bundle["roster"]:
                    row_fields = cells | ({"node_id", "role"} if version == 3 else {"node_id"})
                    self.assertSetEqual(set(row), row_fields, reader)
                    for name in cells:
                        expected = cell_fields
                        if (row["node_id"], name) == ("builder-a", "liveness"):
                            expected = cell_fields | {"named_time"}
                            self.assertEqual("no_report_since", row[name]["value"], reader)
                        self.assertSetEqual(set(row[name]), expected, f"{reader} (roster.{name})")

    def test_expired_presence_keeps_named_time_and_never_infers_idle(self):
        reported = datetime.now(timezone.utc) - timedelta(seconds=300)
        PresenceService(self.root).report_self("builder-a", ttl_seconds=60, now=reported)
        document = self.bundle()
        row = document["roster"][0]
        self.assertEqual("no_report_since", row["liveness"]["value"])
        self.assertEqual("MEASURED", row["liveness"]["stamp"])
        self.assertGreaterEqual(row["liveness"]["age_seconds"], 300)
        expires = datetime.fromisoformat(row["liveness"]["named_time"].replace("Z", "+00:00"))
        self.assertLess(abs((expires - reported).total_seconds() - 60), 0.01)
        self.assertEqual("UNKNOWN", row["activity"]["stamp"])
        self.assertIsNone(row["activity"]["value"])
        self.assertEqual("UNKNOWN", document["roster"][1]["liveness"]["stamp"])
        validate_json_schema(document, SCHEMA)

    def test_legacy_fixture_still_validates_and_old_receipt_fields_are_byte_identical(self):
        legacy = json.loads((FIXTURES / "legacy-v2.json").read_text(encoding="utf-8"))
        self.assertNotIn("roster", legacy)
        validate_json_schema(legacy, SCHEMA)
        # Export exactly this fixed durable input through the current producer.
        self.root = FloatiRoot.open_direct_home(self.base / "legacy-fleet", create=True)
        grant = ConfluenceGrantLedger(self.root).grant("puddle", "legacy-grant")
        legacy.update(tenant_id=self.root.tenant_id, grant_id=grant["id"], snapshot_at=grant["timestamp"])
        expected_bytes = (json.dumps(legacy, indent=2) + "\n").encode()
        current = self.bundle()
        hold = current["fleet_state"].pop("load_hold")
        validate_json_schema(current, SCHEMA)
        self.assertEqual([], current.pop("roster"))
        current.pop("fleet_state")
        self.assertEqual("none", hold["state"])
        self.assertEqual(current["snapshot_at"], hold["observed_at"])
        current["snapshot_at"] = grant["timestamp"]
        self.assertEqual(expected_bytes, (json.dumps(current, indent=2) + "\n").encode())

    def test_schema_change_only_adds_an_optional_roster(self):
        previous = json.loads((FIXTURES / "schema-before.json").read_text(encoding="utf-8"))
        current = json.loads(SCHEMA.read_text(encoding="utf-8"))
        self.assertNotIn("roster", current["required"])
        current["properties"].pop("roster")
        current["properties"].pop("fleet_state")
        current.pop("$defs")
        self.assertEqual(previous, current)

    def test_schema_accepts_all_stamps_and_rejects_missing_age(self):
        document = self.bundle()
        for stamp in ("MEASURED", "DERIVED", "ESTIMATE", "UNKNOWN"):
            with self.subTest(stamp=stamp):
                document["roster"][0]["harness"]["stamp"] = stamp
                validate_json_schema(document, SCHEMA)
        for field in ("stamp", "observed_at", "age_seconds"):
            with self.subTest(missing=field):
                invalid = copy.deepcopy(document)
                del invalid["roster"][0]["harness"][field]
                with self.assertRaises(SchemaValidationError):
                    validate_json_schema(invalid, SCHEMA)

    def test_fleet_state_names_absent_waiter_evidence_without_inventing_cpu(self):
        from floati.confluence_fleet_state import project_fleet_state

        document = self.bundle()
        self.assertIn("fleet_state", document)
        state = document["fleet_state"]
        observed_at = datetime.fromisoformat(state["observed_at"].replace("Z", "+00:00"))
        self.assertEqual(state, project_fleet_state(self.root, observed_at))
        self.assertEqual([], state["archive_retention"]["epochs"])
        self.assertFalse(state["archive_retention"]["keep_forever"])
        self.assertIsNone(state["archive_retention"]["last_removal_receipt"])
        self.assertEqual(["builder-a", "builder-b"],
                         [row["node_id"] for row in state["waiters"]])
        for row in state["waiters"]:
            for field, reason in (("mode", "waiter_observation_absent"),
                                  ("last_wake", "wake_receipt_absent"),
                                  ("idle_cpu", "idle_cpu_not_measured")):
                self.assertEqual("UNKNOWN", row[field]["stamp"])
                self.assertIsNone(row[field]["value"])
                self.assertEqual(reason, row[field]["reason"])
        validate_json_schema(document, SCHEMA)
        self.assertNotIn("fleet_state", self.bundle(version=1))

    def test_optional_fleet_state_preserves_the_entire_previous_v2_schema(self):
        previous = json.loads((FIXTURES / "schema-before-fleet-state.json").read_text())
        current = json.loads(SCHEMA.read_text())
        self.assertNotIn("fleet_state", current["required"])
        current["properties"].pop("fleet_state")
        current["$defs"].pop("fleet_cell")
        self.assertEqual(previous, current)
        examples = json.loads((FIXTURES / "fleet-state-compatibility.json").read_text())
        for document in examples["schemas/v0/receipts-read-bundle-v2.schema.json"]:
            validate_json_schema(document, FIXTURES / "schema-before-fleet-state.json")
            validate_json_schema(document, SCHEMA)

    def test_last_wake_ignores_queued_and_refused_attempts(self):
        from floati.jsonl import append_record
        for ordinal, (outcome, stamp) in enumerate((
                ("woke", "2026-10-01T12:00:00Z"),
                ("queued", "2026-10-02T12:00:00Z"),
                ("refused", "2026-10-03T12:00:00Z"))):
            row = {"schema_version": 1, "kind": "wake_attempt_receipt",
                   "id": "wake-attempt-018f7e9b3c117abc8def0123456789a" + str(ordinal),
                   "tenant_id": self.root.tenant_id, "timestamp": stamp,
                   "node_id": "builder-a", "acting_session_id": "observed-session",
                   "message_worker_session_id": None, "idempotency_key": "attempt-" + str(ordinal),
                   "item_ids": ["msg-018f7e9b3c117abc8def0123456789ab"],
                   "decision_receipt_id": "wake-hold-018f7e9b3c117abc8def0123456789ab",
                   "outcome": outcome, "reason_code": "wake_decision_missing" if outcome == "refused" else None}
            append_record(self.root, "receipts/wakes/builder-a.jsonl", row,
                          allowed_kinds={"wake_attempt_receipt"})
        document = self.bundle()
        cell = document["fleet_state"]["waiters"][0]["last_wake"]
        self.assertEqual("MEASURED", cell["stamp"])
        self.assertEqual("2026-10-01T12:00:00Z", cell["value"])
        self.assertEqual("wake-attempt-018f7e9b3c117abc8def0123456789a0", cell["receipt_id"])
        validate_json_schema(document, SCHEMA)

    def test_bundle_preserves_the_observed_waiter_backend_stamp_and_expiry(self):
        from floati.quiet_window import NativeHost
        from floati.waiter_state import write_waiter_observation

        now = datetime(2026, 11, 29, 12, 0, 0, 123400, tzinfo=timezone.utc)
        expires = now + timedelta(seconds=120)
        self.assertTrue(write_waiter_observation(self.root, "builder-a", "blocking",
                        expires, observed_at=now))
        for instant, reason in (
            (now - timedelta(microseconds=100), "waiter_observation_in_future"),
            (now + timedelta(microseconds=100), None),
            (now + timedelta(microseconds=700), None),
            (expires - timedelta(microseconds=100), None),
            (expires, "waiter_observation_expired"),
            (expires + timedelta(microseconds=100), "waiter_observation_expired"),
        ):
            with self.subTest(instant=instant), mock.patch.object(
                NativeHost, "wall", return_value=instant.timestamp()
            ):
                document = self.bundle()
                cell = document["fleet_state"]["waiters"][0]["mode"]
                if reason is None:
                    self.assertEqual("MEASURED", cell["stamp"])
                    self.assertEqual("blocking", cell["value"])
                    self.assertEqual(now.isoformat(), cell["observed_at"])
                    self.assertEqual(expires.isoformat(), cell["valid_until"])
                else:
                    self.assertEqual("UNKNOWN", cell["stamp"])
                    self.assertIsNone(cell["value"])
                    self.assertEqual(reason, cell["reason"])
                self.assertEqual(instant, datetime.fromisoformat(
                    document["fleet_state"]["observed_at"].replace("Z", "+00:00")))
                validate_json_schema(document, SCHEMA)

    def test_archive_member_alias_is_rejected_before_external_bytes_are_read(self):
        from tests.test_archive_retention_doctor import ArchiveRetentionDoctorTests

        fixture = ArchiveRetentionDoctorTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        ConfluenceGrantLedger(self.root).grant("puddle", "archive-alias-control")
        external = self.base / "external-events.jsonl"
        external.write_bytes(b"private external data\n")
        member = fixture.archive / "events.jsonl"
        member.unlink()
        member.symlink_to(external)
        native = Path.read_bytes

        def reject_external(path):
            self.assertNotEqual(external, path.resolve(), "Confluence read an external archive member")
            return native(path)

        with mock.patch.object(Path, "read_bytes", reject_external):
            with self.assertRaises(FloatiError):
                self.bundle()

    def test_archive_projection_holds_the_shared_epoch_barrier(self):
        from floati import confluence_fleet_state as subject
        from floati.bus_epoch import _require_owned_epoch_guard

        original = subject.read_archive_policy

        def read_policy(root):
            _require_owned_epoch_guard(root)
            return original(root)

        with mock.patch.object(subject, "read_archive_policy", read_policy):
            self.bundle()

    def test_deeply_nested_waiter_observation_is_named_unknown(self):
        path = self.root.path / "state/waiter-observations/builder-a.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[" * 1000 + "0" + "]" * 1000)
        cell = self.bundle()["fleet_state"]["waiters"][0]["mode"]
        self.assertEqual("UNKNOWN", cell["stamp"])
        self.assertEqual("waiter_observation_invalid", cell["reason"])

    def test_bundle_ignores_unrelated_archive_names(self):
        baseline = self.bundle()["fleet_state"]["archive_retention"]
        notes = self.root.path / "archive-notes.txt"
        notes.write_text("operator notes")
        state = self.bundle()["fleet_state"]["archive_retention"]
        self.assertEqual(baseline, state)
        self.assertEqual("operator notes", notes.read_text())

    def test_bundle_observes_one_epoch_while_roll_competes_with_roster(self):
        import fcntl
        import os

        from floati.bus_epoch import roll_bus_epoch
        from floati.events import EventLog
        from floati.planes import AuthorityGrantStore
        from floati.roster import project_roster

        EventLog(self.root).send("builder-a", "builder-b", "floati", "a" * 40,
                                "note.md", "before roll", idempotency_key="before-roll")
        AuthorityGrantStore(self.root).grant_exact("bus-epoch-roll", "builder-a", 1, datetime.now(timezone.utc))
        roll_args = {"actor": "builder-a", "idempotency_key": "during-export"}
        def project_with_competing_roll(root, observed_at):
            descriptor = os.open(root.path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return project_roster(root, observed_at)
            finally:
                os.close(descriptor)
            next_stamp = (observed_at + timedelta(seconds=1)).isoformat(
                timespec="milliseconds").replace("+00:00", "Z")
            with mock.patch("floati.registry.utc_now", return_value=next_stamp):
                roll_bus_epoch(root, **roll_args)
            return project_roster(root, observed_at)

        with mock.patch("floati.roster.project_roster", side_effect=project_with_competing_roll):
            observed = self.bundle()
        self.assertEqual([], observed["fleet_state"]["archive_retention"]["epochs"])
        roll_bus_epoch(self.root, **roll_args)
        self.assertEqual(1, len(self.bundle()["fleet_state"]["archive_retention"]["epochs"]))

    def test_fleet_state_exports_archive_size_expiry_policy_and_removal_receipt(self):
        from floati.epoch_rotation import maintenance
        from floati.jsonl import read_records_snapshot
        from floati.archive_retention import REMOVAL_LEDGER, REMOVAL_KIND
        from tests.test_archive_retention_doctor import ArchiveRetentionDoctorTests

        fixture = ArchiveRetentionDoctorTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.root = fixture.root
        ConfluenceGrantLedger(self.root).grant("puddle", "archive-bundle")
        stamp = datetime.fromisoformat(fixture.receipt["timestamp"].replace("Z", "+00:00"))
        expiry = (stamp + timedelta(days=30)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        for forever in (False, True):
            with self.subTest(keep_forever=forever):
                policy = self.root.path / "state/archive-policy.json"
                policy.write_text(json.dumps({"schema_version": 1, "keep_forever": forever}))
                maintenance(self.root, actor="sender", trigger="send")
                before = {p.relative_to(self.root.path): p.read_bytes()
                          for p in self.root.path.rglob("*") if p.is_file()}
                document = self.bundle()
                state = document["fleet_state"]["archive_retention"]
                self.assertEqual(forever, state["keep_forever"])
                self.assertEqual(1, len(state["epochs"]))
                epoch = state["epochs"][0]
                self.assertEqual(fixture.receipt["epoch_id"], epoch["epoch_id"])
                self.assertEqual(fixture.archive.stat().st_size, epoch["size_bytes"])
                self.assertEqual(None if forever else expiry, epoch["expires_at"])
                self.assertFalse(epoch["expired"])
                self.assertFalse(epoch["removed"])
                self.assertEqual(before, {p.relative_to(self.root.path): p.read_bytes()
                                         for p in self.root.path.rglob("*") if p.is_file()})
                validate_json_schema(document, SCHEMA)

        policy.write_text(json.dumps({"schema_version": 1, "keep_forever": False}))

        class FutureClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return stamp + timedelta(days=30, seconds=1)

        with mock.patch("floati.epoch_rotation.datetime", FutureClock):
            maintenance(self.root, actor="sender", trigger="send")
        removed = read_records_snapshot(self.root, REMOVAL_LEDGER, allowed_kinds={REMOVAL_KIND})[-1]
        state = self.bundle()["fleet_state"]["archive_retention"]
        self.assertEqual(removed, state["last_removal_receipt"])
        self.assertEqual(0, state["epochs"][0]["size_bytes"])
        self.assertTrue(state["epochs"][0]["removed"])
