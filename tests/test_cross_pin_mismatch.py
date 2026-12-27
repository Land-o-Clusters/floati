"""FLOATI-20-PIN-MISMATCH-NEEDS-1: a pin mismatch is a finding that `needs show`, `status` and `doctor` project.

Design l.2887 ("Mismatch to needs"): the automatic `needs` write is dropped. `cross_pin_mismatch` is a data record,
written by class I (`remote_session_refused`) or by the class-L dialler (`remote_transport_attempt`). The three
surfaces project it as a finding; the projection is pure, computed when read and never written.
"""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
import unittest

import tests  # noqa: F401  Pin HOME before any product import resolves a path.
from floati.errors import ProtocolRefusal
import tests.test_cross_lan as lan

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
_SENDER = "local"


def _census(path):
    """Every entry under `path`: its kind, mode and bytes (or link target)."""
    entries = []
    for current, directories, files in os.walk(path):
        for name in sorted(directories + files):
            entry = Path(current) / name
            info = entry.lstat()
            if entry.is_symlink():
                body = os.readlink(entry)
            elif entry.is_file():
                body = entry.read_bytes()
            else:
                body = None
            entries.append((str(entry.relative_to(path)), info.st_mode, body))
    return sorted(entries)


class PinMismatchFindingTests(unittest.TestCase):
    """A root whose journal holds a dial that failed its pin check, written by the product's own dial path."""

    setUpClass = classmethod(lan.CrossLanTests.setUpClass.__func__)
    setUp = lan.CrossLanTests.setUp

    def mismatched_root(self, *, mismatch=True):
        from floati import fixture_ids
        from floati.cross_authority import Capability
        from floati.cross_journal import CrossJournal
        from floati.cross_lan import LanTransport, TlsIdentity, TlsRuntime
        from floati.registry import Registry
        from floati.root import FloatiRoot
        from tests.cross_pair_fixtures import _run_pair

        base = Path(self.root.name)
        (base / "pair").mkdir(mode=0o700)
        show, join = _run_pair(base / "pair", "transport", None, ((), ()), self.leaves)
        pair = join.active["pair_id"]
        caller = Capability("L", pair, verb="send")
        backend = join.backend

        def material(owner, record):
            backend.effects.require_record(owner.journal_id, record)
            cert, key, local = self.leaves[join.role]
            return backend.material.item.gate_root, TlsIdentity(cert, key, local, bytes.fromhex(record["peer_der"]))

        journal = CrossJournal(backend.directory, anchor_store=backend.anchor, enable_inventory=backend.inventory,
                               enable_approval=lambda phase, row: row == backend.start,
                               authorize_local_send=lambda cap, sender: cap == caller and sender == _SENDER,
                               dial_prerequisites=lambda *_: True,
                               prove_pair_material=lambda record, **_: bool(material(backend.owner, record)),
                               verify_endpoint=lambda record, owner: "unproved")
        transport = LanTransport(journal, TlsRuntime.current(), ssh_runtime=SimpleNamespace(open=None),
                                 pair_material=material)
        receipt = None
        if mismatch:
            request = {"verb": "send", "envelope_fields": {
                "v": 5, "kind": "message", "message_class": "normal", "pair_id": pair, "direction": "T-to-S",
                "sender_node": _SENDER, "recipient_node": "peer", "reply_to": None,
                "repo": None, "sha": None, "doc": None, "note": "pin fixture",
            }}
            source = journal.allocate_outbound(caller, "pin-fixture", request, "2026-12-14T00:00:00.000Z")

            def refuse():
                # The refusal cross_lan_tls raises when the verified leaf differs from the pinned one.
                raise ProtocolRefusal("cross_pin_mismatch", "The verified TLS leaf differs from the paired leaf.")

            transport._runtime = SimpleNamespace(require=refuse)
            with self.assertRaises(ProtocolRefusal) as refused:
                transport.dial(caller, source.record_id, _SENDER, monotonic() + 20)
            self.assertEqual("cross_pin_mismatch", refused.exception.code)
            receipt = refused.exception.refusal_detail["receipt_id"]
            row = journal.read_committed().records[-1]
            self.assertEqual((receipt, "remote_transport_attempt", "UNKNOWN", "cross_pin_mismatch"),
                             (row["id"], row["kind"], row["outcome"], row["code"]))
        root = FloatiRoot.open_direct_home(base / "fleet", create=True)
        Registry(root).register(fixture_ids.builder("a"), "Codex")
        shutil.copytree(backend.directory, root.tenant_home / "cross", symlinks=True)
        return root, pair, receipt

    def run_cli(self, *args):
        from floati.cli import main

        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            code = main(list(args))
        return code, json.loads(out.getvalue())["evidence"]

    def surfaces(self, root):
        """`needs show`, `status`, and `doctor` both ways (a source checkout and the installed package).

        Each read must leave the root byte-identical. The one exception is SN-R1: `doctor` is an instrumented
        verb, so the CLI appends exactly one `timing_receipt` row to its own timing ledger, at the base too.
        """
        from floati.doctor_package import installed_doctor

        timings = "receipts/timings/doctor.jsonl"
        results = []
        for name, read in (
            ("needs show", lambda: self.run_cli("needs", "show", "--root", str(root.path))[1]),
            ("status", lambda: self.run_cli("status", "--root", str(root.path))[1]),
            ("doctor --source", lambda: self.run_cli("doctor", "--root", str(root.path),
                                                     "--source", str(REPOSITORY_ROOT))[1]),
            ("installed doctor", lambda: installed_doctor(str(root.path))[0]),
        ):
            before = dict((entry[0], entry) for entry in _census(root.path))
            results.append(read())
            after = dict((entry[0], entry) for entry in _census(root.path))
            changed = {path for path in before.keys() | after.keys() if before.get(path) != after.get(path)}
            if name == "doctor --source":
                self.assertLessEqual(changed, {"receipts/timings", timings, timings + ".lock"}, name)
                prior = before[timings][2] if timings in before else b""
                grown = after[timings][2]
                self.assertTrue(grown.startswith(prior), name)
                added = grown[len(prior):].splitlines()
                self.assertEqual(["timing_receipt"], [json.loads(line)["kind"] for line in added], name)
            else:
                self.assertEqual(set(), changed, f"{name} wrote to the root")
        return tuple(results)

    def test_a_dial_pin_mismatch_is_a_finding_in_needs_show_status_and_doctor(self):
        root, pair, receipt = self.mismatched_root()
        needs, status, doctor, installed = self.surfaces(root)
        for name, projection in (("needs show", needs.get("cross_pin_mismatch")),
                                 ("status", status.get("cross_pin_mismatch"))):
            with self.subTest(surface=name):
                self.assertIsNotNone(projection, f"{name} does not project pin mismatches")
                self.assertEqual(("read", None), (projection["state"], projection["cause"]))
                item, = projection["items"]
                self.assertEqual((pair, "peer", 1), (item["pair_id"], item["label"], item["count"]))
                self.assertEqual((receipt, "dial", "T-to-S"),
                                 (item["latest"]["record_id"], item["latest"]["source"], item["latest"]["direction"]))
                from floati.cross_findings import DIAL, REMEDY
                self.assertEqual((DIAL.format(label="peer", count=1), REMEDY.format(label="peer", root=root.path)),
                                 (item["detail"], item["remedy"]))
        self.assertEqual(1, needs["counts"].get("cross_pin_mismatch"), needs["counts"])
        # The published status artifact carries the projection under its schema.
        from floati.cli import main
        from tests.schema_validation import validate_json_schema
        out = StringIO()
        with redirect_stdout(out), redirect_stderr(StringIO()):
            self.assertEqual(0, main(["status", "--root", str(root.path), "--json"]))
        document = json.loads(out.getvalue())
        self.assertEqual(status["cross_pin_mismatch"], document["evidence"]["cross_pin_mismatch"])
        validate_json_schema(document, REPOSITORY_ROOT / "schemas/v1/fleet-status-artifact.schema.json")
        for name, artifact in (("doctor --source", doctor), ("installed doctor", installed)):
            with self.subTest(surface=name):
                found = [row for row in artifact["findings"] if row["code"] == "cross_pin_mismatch"]
                self.assertEqual(1, len(found), f"{name} has no pin mismatch finding")
                self.assertEqual("warning", found[0]["severity"])
                self.assertIn(pair, found[0]["subject"])
                self.assertTrue(found[0]["detail"] and found[0]["remediation"], found[0])

    def test_needs_show_status_and_doctor_leave_the_root_byte_identical_with_a_mismatch_present(self):
        root, pair, _ = self.mismatched_root()
        cross = str(Path(root.tenant_home.relative_to(root.path)) / "cross")
        before = [entry for entry in _census(root.path) if not entry[0].startswith("receipts/timings")]
        self.assertTrue(any(name.startswith(cross + "/journal-g") for name, *_ in before),
                        "the fixture has no cross journal under the root")
        needs, status, doctor, installed = self.surfaces(root)  # Checks each read on its own, too.
        self.assertEqual(before, [entry for entry in _census(root.path) if not entry[0].startswith("receipts/timings")],
                         "a surface wrote to the root while reading pin mismatches")
        # The read happened: every surface reports the record it saw.
        self.assertEqual([pair], [item["pair_id"] for item in needs["cross_pin_mismatch"]["items"]])
        self.assertEqual([pair], [item["pair_id"] for item in status["cross_pin_mismatch"]["items"]])
        for artifact in (doctor, installed):
            self.assertEqual(1, sum(row["code"] == "cross_pin_mismatch" for row in artifact["findings"]))

    def test_a_root_without_a_mismatch_has_none_and_an_unreadable_journal_is_unknown(self):
        root, _, _ = self.mismatched_root(mismatch=False)
        needs, status, doctor, installed = self.surfaces(root)
        for projection in (needs["cross_pin_mismatch"], status["cross_pin_mismatch"]):
            self.assertEqual(("read", []), (projection["state"], projection["items"]))
        for artifact in (doctor, installed):
            self.assertFalse(any(row["code"].startswith("cross_pin_mismatch") for row in artifact["findings"]))
        journal_file, = sorted((root.tenant_home / "cross").glob("journal-g*.jsonl"))
        data = journal_file.read_bytes()
        journal_file.write_bytes(data[:-2] + b"X\n")
        needs, status, doctor, installed = self.surfaces(root)
        for projection in (needs["cross_pin_mismatch"], status["cross_pin_mismatch"]):
            self.assertEqual(("unknown", [], "cross_journal_corrupt"),
                             (projection["state"], projection["items"], projection["cause"]))
        for artifact in (doctor, installed):
            unknown = [row for row in artifact["findings"] if row["code"] == "cross_pin_mismatch_unknown"]
            self.assertEqual(1, len(unknown), artifact["findings"])
            self.assertEqual("warning", unknown[0]["severity"])

    def test_a_root_without_a_cross_journal_projects_none(self):
        from floati.registry import Registry
        from floati.root import FloatiRoot
        from floati import fixture_ids

        root = FloatiRoot.open_direct_home(Path(self.root.name) / "plain", create=True)
        Registry(root).register(fixture_ids.builder("a"), "Codex")
        needs, status, doctor, installed = self.surfaces(root)
        for projection in (needs["cross_pin_mismatch"], status["cross_pin_mismatch"]):
            self.assertEqual(("none", [], None), (projection["state"], projection["items"], projection["cause"]))
        self.assertEqual(0, needs["counts"]["cross_pin_mismatch"])


class PinMismatchProjectionTests(unittest.TestCase):
    """The pure projection over committed records: both writers, active pairs only, nothing else."""

    @staticmethod
    def rows():
        active = {"kind": "cross_pair_active", "schema_version": 0, "id": "cross-pair-active-" + "a" * 32,
                  "pair_id": "a" * 32, "label": "studio"}
        gone = dict(active, id="cross-pair-active-" + "b" * 32, pair_id="b" * 32, label="old")
        revoked = {"kind": "cross_pair_revoked", "schema_version": 0, "id": "cross-pair-revoked-" + "b" * 32,
                   "pair_id": "b" * 32}
        dial = {"kind": "remote_transport_attempt", "schema_version": 2, "id": "dial-1-outcome", "pair_id": "a" * 32,
                "direction": "S-to-T", "outcome": "UNKNOWN", "code": "cross_pin_mismatch"}
        listener = {"kind": "remote_session_refused", "schema_version": 1, "id": "refused-1", "pair_id": "a" * 32,
                    "direction": "T-to-S", "code": "cross_pin_mismatch"}
        other = dict(dial, id="dial-2-outcome", code="cross_peer_silent_close")
        old_pair = dict(listener, id="refused-2", pair_id="b" * 32)
        rows = [active, gone, dial, other, old_pair, revoked, listener]
        return [dict(row, seq=index, prev="0" * 64) for index, row in enumerate(rows, 1)]

    def test_both_writers_count_for_an_active_pair_and_nothing_else_does(self):
        from floati.cross_findings import pin_mismatches

        item, = pin_mismatches(self.rows())
        self.assertEqual(("a" * 32, "studio", 2), (item["pair_id"], item["label"], item["count"]))
        self.assertEqual({"record_id": "refused-1", "seq": 7, "source": "listener", "direction": "T-to-S"},
                         item["latest"])
        self.assertEqual({"record_id": "dial-1-outcome", "seq": 3, "source": "dial", "direction": "S-to-T"},
                         item["first"])

    def test_times_seen_counts_the_source_the_sentence_names(self):
        from floati.cross_findings import LISTENER, _presented, pin_mismatches

        item, = pin_mismatches(self.rows())
        self.assertEqual({"dial": 1, "listener": 1}, item["sources"])
        shown = _presented(item, SimpleNamespace(path=Path("/fixture/root")))
        # The latest is the listener's refusal: its sentence counts refusals only, never the dial.
        self.assertEqual(LISTENER.format(label="studio", count=1), shown["detail"])

    def test_latest_source_lower_bound_survives_a_connection_rewrite(self):
        from floati.cross_findings import _presented, pin_mismatches
        from tests.test_cross_connections import P, RewriteTests, small_room

        fixture = RewriteTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()

        def dial(n):
            attempt = f"cross-local-dial-{n:032x}"
            fixture.write("L", "send", {
                "schema_version": 2, "kind": "remote_transport_attempt", "pair_id": P,
                "id": attempt + "-outcome", "attempt_id": attempt, "direction": "T-to-S",
                "outbound_id": "outbound", "delivery_seq": 1, "envelope_id": "renv-" + "a" * 32,
                "envelope_digest": "b" * 64, "outcome": "UNKNOWN", "code": "cross_pin_mismatch",
            })

        def check(source, count, total):
            with self.subTest(source=source, count=count, total=total):
                item, = pin_mismatches(fixture.journal.read_committed().records)
                self.assertEqual((source, count, total),
                                 (item["latest"]["source"], item["sources"][source], item["count"]))
                detail = _presented(item, fixture.root)["detail"]
                self.assertIn("Floati sent it nothing." if source == "dial" else "Floati refused it.", detail)
                self.assertTrue(detail.endswith(f"The count for this kind of failure is at least {count}."), detail)

        dial(1)
        check("dial", 1, 1)
        fixture.refused_session(1, "cross_pin_mismatch")
        check("listener", 1, 2)
        dial(2)
        check("dial", 2, 3)
        fixture.refused_session(2, "cross_pin_mismatch")
        check("listener", 2, 4)
        with small_room(rows=4, newest=2):
            self.assertTrue(fixture.rewrite())
        check("listener", 1, 2)
        dial(3)
        check("dial", 2, 3)

    def test_the_projection_changes_none_of_its_input(self):
        from copy import deepcopy
        from floati.cross_findings import pin_mismatches

        rows = self.rows()
        kept = deepcopy(rows)
        pin_mismatches(rows)
        self.assertEqual(kept, rows)


if __name__ == "__main__":
    unittest.main()
