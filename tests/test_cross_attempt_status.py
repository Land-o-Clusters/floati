"""Fresh ordinary cross status after a local pairing opening (R12.S.1)."""
from contextlib import contextmanager
from dataclasses import replace
import fcntl
import os
import unittest
from unittest.mock import patch

from floati import cross_optin
from floati.cross_attended import approved_completion, verified_start
from floati.cross_authority import Capability
from floati.cross_coordinates import refold_trust, semantic
from floati.cross_journal import CrossJournal
from floati.cross_keystore import FixtureStore
from floati.cross_pair_services import InstalledPairServices
from floati.cross_pair_storage import JournalOpenings
from floati.cross_reserve import project
from tests import test_cross_optin as fixtures


ADVICE = "The other machine may have paired alone. Check its pairing screen or status."
SINGLE = ["Recorded pairing attempt in this folder", "The attempt stopped before this machine saved a pair.",
          "Nothing was paired here in this attempt. " + ADVICE]
UNKNOWN = ["If you lost the pairing screen",
           "Floati cannot tell how this attempt ended from the records here. Check the other machine too."]
ABORT = {"causes": {"abort": 1}, "copy": SINGLE}
UNRESOLVED = {"copy": UNKNOWN}


class AttemptStatusTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.InstalledPairingTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root, self.store = self.case.enabled()

    def journal(self):
        return self.case.journal(self.root, self.store)

    def opened(self, role="T"):
        return JournalOpenings(self.journal()).open(role)

    def ended(self, role="T", abandoned=False):
        opening = self.opened(role)
        JournalOpenings(self.journal()).close(opening, abandoned=abandoned)
        return opening

    def status(self, code=0, store=None):
        store = store or self.store
        answers = []
        for _ in range(2):
            with self.case.backend(self.root, store) as backend,\
                    patch.object(store, "replace", side_effect=AssertionError("store write")),\
                    patch.object(cross_optin, "repair_store", side_effect=AssertionError("repair")):
                result, evidence = self.case.run_cli(self.root, "status")
            self.assertEqual(1, backend.call_count)
            self.assertEqual(code, result)
            self.assertEqual("read", evidence["state"])
            self.assertNotIn("repair", evidence)
            answers.append(evidence)
        self.assertTrue(answers[0] == answers[1], "second fresh result changed")
        return answers[0]

    def test_single_retained_abort_and_compaction(self):
        empty = self.status()
        self.assertNotIn("pairing_attempts", empty)
        opening = self.ended()
        view = self.journal().read_committed(require_settled=True)
        rows = view.records
        start, = [verified_start(semantic(r)) for r in rows if r.get("phase") == "enable_started"]
        self.assertTrue(start["plan"]["root"] == str(self.root.tenant_home))
        complete, = [r for r in rows if r.get("phase") == "enable_complete"]
        self.assertTrue(semantic(complete) == approved_completion(start))
        self.assertTrue(refold_trust(rows) == self.store.anchor.read().trust)
        self.assertFalse(project(rows).pair_history or project(rows).open_ceremonies)
        first, last = [r for r in rows if r["kind"] in ("cross_ceremony_opened", "cross_ceremony_closed")]
        self.assertTrue(complete["seq"] < first["seq"] < last["seq"])
        self.assertEqual((1, 2, "abort"), (first["schema_version"], last["schema_version"], last["cause"]))
        self.assertTrue(all(row[k] == v for row in (first, last) for k, v in opening.scope().items()))
        self.assertTrue((opening.enable_id, opening.enable_generation) ==
                        (start["enable_id"], start["enable_generation"]))
        with patch.object(self.store.anchor, "read", wraps=self.store.anchor.read) as read:
            self.journal().read_committed()
            ordinary = read.call_count
            read.reset_mock()
            settled = self.status()
            self.assertEqual(ordinary * 2, read.call_count)
        self.assertEqual(ABORT, settled.pop("pairing_attempts", None))
        self.assertTrue(empty == settled)
        # Like the H29 control, release three attempts to outweigh the successor metadata.
        self.ended("S")
        self.ended(abandoned=True)
        self.assertEqual("compacted", self.journal().compact(Capability("L", verb="compact"))["state"])
        after = self.journal().read_committed(require_settled=True)
        self.assertGreater(after.generation, view.generation)
        self.assertEqual(3, project(after.records).quota_count)
        self.assertFalse(any(r["kind"].startswith("cross_ceremony_") for r in after.records))
        self.assertTrue(empty == self.status())

    def test_equivalent_sides_mixed_causes_and_outstanding(self):
        self.ended("S")
        with self.subTest("same abort without inferring a side"):
            self.assertEqual(ABORT, self.status().get("pairing_attempts"))
        other = self.opened()
        with self.subTest("an unrelated opening cannot hide the abort"):
            self.assertEqual(dict(ABORT, copy=SINGLE + UNKNOWN), self.status().get("pairing_attempts"))
        JournalOpenings(self.journal()).close(other)
        self.ended(abandoned=True)
        self.assertEqual({"causes": {"abort": 2, "crash": 1}, "copy": [
            "This folder records 3 attempts that ended without saving a pair here. " + ADVICE]},
            self.status().get("pairing_attempts"))

    def test_outstanding_alone_and_abandoned_closure(self):
        first = self.opened()
        self.assertEqual(UNRESOLVED, self.status().get("pairing_attempts"))
        JournalOpenings(self.journal()).close(first, abandoned=True)
        self.assertEqual({"causes": {"crash": 1}, "copy": SINGLE}, self.status().get("pairing_attempts"))

    def attended(self):
        effects = self.case.installed(self.store, self.root)
        return InstalledPairServices(self.root, self.store, effects).pair_backend(self.root)

    def interrupt_disable_after(self, step):
        execute = CrossJournal._execute_closeout_step
        published = []

        def interrupt(journal, capability, record):
            result = execute(journal, capability, record)
            self.assertEqual("committed", result.status)
            published.append(record.get("phase") or record["cause"])
            if published[-1] == step:
                raise OSError("interrupted after publication")
            return result

        with patch.object(CrossJournal, "_execute_closeout_step", interrupt):
            self.assertEqual(35, self.case.turn(self.root, self.store, "disable")[0])
        self.assertEqual(["disable_started"] + (["disabled"] if step == "disabled" else []), published)

    def finish_across_stop(self, step, causes):
        first = self.attended()
        with first.exclusive():
            self.assertEqual("absent", first.finish(first.open("S")).state)
        self.assertEqual(ABORT, self.status()["pairing_attempts"])
        backend = self.attended()
        with backend.exclusive():
            opening = backend.open("T")
            staged = backend.resources.staging / opening.token
            staged.mkdir(mode=0o700)
            (staged / "leaf.cnf").write_bytes(b"fixture")
            discard = backend.resources.discard_staged

            def interrupt_before_discard(current):
                # Finish passed its live check and still holds the staging lock.
                self.interrupt_disable_after(step)
                if step == "disable_started":
                    self.assertEqual(dict(ABORT, copy=SINGLE + UNKNOWN), self.status()["pairing_attempts"])
                return discard(current)

            with patch.object(backend.resources, "discard_staged", interrupt_before_discard):
                self.assertEqual("absent", backend.finish(opening).state)
            self.assertFalse(staged.exists())
        view = self.attended().journal.read_committed(require_settled=True)
        stop, = [r for r in view.records if r.get("phase") == "disable_started"]
        prior, last = [r for r in view.records if r["kind"] == "cross_ceremony_closed"]
        self.assertTrue(prior["seq"] < stop["seq"] < last["seq"])
        self.assertTrue(all(last[k] == v for k, v in opening.scope().items()))
        self.assertFalse(project(view.records).open_ceremonies or project(view.records).pair_history)
        status = self.status()
        self.assertTrue(status["stop"])
        self.assertEqual({"causes": causes, "copy": [
            "This folder records 2 attempts that ended without saving a pair here. " + ADVICE]},
            status.get("pairing_attempts"))

    def test_attended_abort_after_stop_preserves_both_aborts(self):
        self.finish_across_stop("disable_started", {"abort": 2})
        self.assertEqual(0, self.case.turn(self.root, self.store, "disable")[0])
        off = self.status()  # A complete stop is settled, so its attempts can be counted.
        self.assertEqual("Cross-machine is off for this folder.", off["copy"])
        self.assertEqual({"abort": 2}, off["pairing_attempts"]["causes"])
        self.assertEqual(0, self.case.turn(self.root, self.store, "enable")[0])
        self.assertNotIn("pairing_attempts", self.status())

    def test_disable_closes_before_attended_finish_resumes(self):
        self.finish_across_stop("disabled", {"abort": 1, "disabled": 1})

    def test_maintenance_with_abandonment_lease_after_stop(self):
        backend = self.attended()
        with backend.exclusive():
            opening = backend.open("S")
        self.interrupt_disable_after("disable_started")

        # An explicit fixture lease for the maintenance writer only.
        @contextmanager
        def lease(key):
            self.assertTrue(key == opening.opening_id)
            with backend.resources.exclusive():
                yield opening.enable_id, opening.enable_generation, key, opening.token

        journal, _ = cross_optin._journal(self.root, self.store, self.case.installed(self.store, self.root),
                                          approve=lambda *_: False, abandoned_ceremony=lease)
        result = journal.close_abandoned_ceremony(Capability("M", verb="maintain"), opening.opening_id)
        self.assertEqual("committed", result.status)
        self.assertEqual({"causes": {"crash": 1}, "copy": SINGLE}, self.status().get("pairing_attempts"))

    def test_pending_restore_and_historical_enable(self):
        self.ended()
        saved = self.case.backup(self.root, "before-stop")
        with self.subTest("missing independent evidence"):
            self.assertEqual(UNRESOLVED, self.status(35, FixtureStore()).get("pairing_attempts"))
        staged = self.case.crashed_ceremony(self.root, self.store)
        fd = os.open(staged.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(35, self.case.turn(self.root, self.store, "disable")[0])
            held = self.status()
            self.assertTrue(held["stop"])
            self.assertEqual({"causes": {"abort": 1, "disabled": 1}, "copy": [
                "This folder records 2 attempts that ended without saving a pair here. " + ADVICE]},
                held.get("pairing_attempts"))
        finally:
            os.close(fd)
        self.assertEqual(0, self.case.turn(self.root, self.store, "disable")[0])
        stopped = self.status()
        self.assertTrue(stopped["stop"])
        self.assertEqual(held["pairing_attempts"], stopped.get("pairing_attempts"))
        self.assertEqual(0, self.case.turn(self.root, self.store, "enable")[0])
        self.assertEqual([1, 2], [g for _, g in self.case.starts(self.root)])
        current = self.status()
        self.assertTrue(current["stop"])
        # Re-enable itself adopts a compacted successor, releasing both closures.
        rows = self.journal().read_committed(require_settled=True).records
        self.assertFalse(any(r["kind"].startswith("cross_ceremony_") for r in rows))
        self.assertNotIn("pairing_attempts", current)
        self.ended()
        self.assertEqual(ABORT, self.status().get("pairing_attempts"))
        old, _ = self.case.starts(self.root)
        self.disputed(dict(r, enable_id=old[0], enable_generation=old[1])
                      if r["kind"].startswith("cross_ceremony_") else r
                      for r in self.journal().read_committed().records)
        self.case.restore(self.root, saved)
        self.assertEqual(UNRESOLVED, self.status(35).get("pairing_attempts"))

    def test_revocation_and_label_reuse_are_not_aborts(self):
        first, _ = self.case.paired(self.root, self.store, "kept")
        self.assertNotIn("pairing_attempts", self.status())
        with self.case.backend(self.root, self.store):
            self.assertEqual(0, self.case.run_cli(self.root, "unpair", "--pair-id", first)[0])
        self.assertNotIn("pairing_attempts", self.status())
        second, _ = self.case.paired(self.root, self.store, "kept")
        prior = self.status()
        self.assertEqual("revoked", self.case.pair_row(prior, first)["state"])
        self.assertEqual("published", self.case.pair_row(prior, second)["state"])
        self.ended()
        status = self.status()
        self.assertTrue(prior["pairs"] == status["pairs"])
        self.assertEqual(ABORT, status.get("pairing_attempts"))

    def test_repair_has_no_attempt_advice(self):
        self.ended()
        with self.case.backend(self.root, self.store), patch.object(cross_optin, "repair_store", return_value={}):
            code, status = self.case.run_cli(self.root, "status", "--repair")
        self.assertEqual((0, "repaired"), (code, status["state"]))
        self.assertNotIn("pairing_attempts", status)

    def disputed(self, records):
        # Subtract or perturb evidence only at the reader boundary. None of
        # these counterfactual views is a witness for a positive result.
        view = self.journal().read_committed(require_settled=True)
        with patch.object(CrossJournal, "read_committed", return_value=replace(view, records=tuple(records))):
            self.assertEqual(UNRESOLVED, self.status().get("pairing_attempts"))

    def test_identity_order_and_scope(self):
        self.ended()
        rows = self.journal().read_committed().records
        opening, close = [r for r in rows if r["kind"].startswith("cross_ceremony_")]
        for key, value in (("enable_id", "b" * 32), ("enable_generation", 2), ("ceremony_token", "a" * 32),
                           ("ceremony_id", "c" * 32), ("id", "other"), ("cause", "other")):
            with self.subTest(key):
                self.disputed(dict(r, **{key: value}) if r is close else r for r in rows)
        with self.subTest("close before opening"):
            self.disputed(close if r is opening else opening if r is close else r for r in rows)
        with self.subTest("open before approval"):
            self.disputed([*rows[:1], opening, *(r for r in rows[1:] if r is not opening)])
        with self.subTest("disabled outside a stop"):
            self.disputed(dict(r, cause="disabled") if r is close else r for r in rows)
        with self.subTest("duplicate closure"):
            self.disputed((*rows, close))
        with self.subTest("unknown history from the full refold"):
            with patch("floati.cross_coordinates.refold_trust", return_value=None):
                self.assertEqual(UNRESOLVED, self.status().get("pairing_attempts"))
        with self.subTest("fixture-only settlement"):
            with patch.object(CrossJournal, "_fixture_mode", True):
                self.assertEqual(UNRESOLVED, self.status().get("pairing_attempts"))
        with self.subTest("another folder"):
            other, _ = self.case.enabled()
            with patch.object(CrossJournal, "read_committed", return_value=self.journal().read_committed()),\
                    self.case.backend(other, self.store):
                self.assertEqual(UNRESOLVED, self.case.run_cli(other, "status")[1].get("pairing_attempts"))
        with self.subTest("ambiguous token"):
            self.disputed((*rows, dict(opening, ceremony_id="d" * 32, id="cross-ceremony-opened-" + "d" * 32)))

    def test_saved_then_revoked_and_lost_history(self):
        self.ended()  # Release these two rows so compaction actually gains space.
        old, _ = self.case.paired(self.root, self.store, "before")
        with self.case.backend(self.root, self.store):
            self.assertEqual(0, self.case.run_cli(self.root, "unpair", "--pair-id", old)[0])
        self.assertEqual("compacted", self.journal().compact(Capability("L", verb="compact"))["state"])
        self.ended()
        rows = self.journal().read_committed(require_settled=True).records
        self.assertTrue(any(r["kind"] == "cross_trust_checkpoint" for r in rows))
        active, = [r for r in rows if r["kind"] == "cross_pair_active"]
        self.assertFalse(project(rows).active_pairs)
        for key, value in (("ceremony_token", active["ceremony_token"]), ("ceremony_id", active["opening_id"])):
            with self.subTest(key):
                def conflicting(row):
                    if row["kind"].startswith("cross_ceremony_"):
                        fields = {key: value}
                        if key == "ceremony_id":
                            fields["id"] = row["kind"].replace("_", "-") + "-" + value
                        return dict(row, **fields)
                    return row
                self.disputed(map(conflicting, rows))
        with self.subTest("last trust steps missing under a carried checkpoint"):
            self.disputed(r for r in rows if r["kind"] not in ("cross_pair_active", "cross_pair_revoked"))
        self.assertEqual(ABORT, self.status().get("pairing_attempts"))
