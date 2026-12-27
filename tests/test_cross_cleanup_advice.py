"""Installed layout and operator scope for recovery advice."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shlex
import shutil
import unittest
from unittest.mock import patch

from floati import cross_keystore, cross_optin, cross_pair_installed as installed
from floati.cli import main
from floati.codex_wait_contract import WORKSPACE_MAP_RELATIVE, encode_workspace_map
from floati.cross_authority import Capability
from floati.cross_pair_storage import JournalOpenings
from floati.seat_declaration import SEAT_MARKER
from tests import test_cross_optin as fixtures, test_cross_stop_guidance as guidance


class CleanupTests(unittest.TestCase):
    def setUp(self):
        g = self.g = guidance.GuidanceTests()
        g.setUp()
        self.addCleanup(g.doCleanups)
        self.home = g.home
        self.journal = g.case.journal(g.root, g.store)
        self.backend = fixtures.FixtureBackend(g.case.directory)
        self.workspace = g.case.directory / "desk"
        cwd = self.workspace / "nested"
        cwd.mkdir(parents=True)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(cwd)

    def pair(self, digit, label="reused"):
        g = self.g
        pair, owner = g.case.paired(g.root, g.store, label, pair_id=digit * 32)
        folder = g.cross / "pairs" / pair
        (g.cross / "staging").mkdir(mode=0o700, exist_ok=True)
        (folder / "leaf.pem").rename(folder / "cert.pem")
        token = folder / "token"
        token.write_text(owner.ceremony_token, encoding="ascii")
        token.chmod(0o600)
        return pair, folder

    def restore(self, digit, *, earlier=False):
        pair, folder = self.pair(digit)
        saved = self.g.case.directory / pair
        shutil.copytree(folder, saved)
        if earlier:
            self.assertEqual(0, self.g.turn("disable")[0])
            self.assertEqual(0, self.g.turn("enable")[0])
        else:
            self.assertEqual(0, self.g.turn("unpair", "--pair-id", pair)[0])
        self.assertFalse(folder.exists())
        shutil.copytree(saved, folder)
        return pair, folder

    def compact(self):
        openings = JournalOpenings(self.journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        self.assertEqual("compacted", self.journal.compact(Capability("L", verb="compact"))["state"])

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_notices_follow_the_stop_across_plan_loss_and_compaction(self, _):
        from floati.cross_journal import CrossJournal

        g = self.g
        self.pair("1")
        self.assertEqual(0, g.turn("disable")[0])
        self.assertEqual(0, g.turn("enable")[0])
        self.journal = g.case.journal(g.root, g.store)
        old, _ = self.pair("5")
        self.assertEqual(0, g.turn("unpair", "--pair-id", old)[0])
        later, _ = self.pair("9", "later")
        live, _ = self.pair("2", "live")
        openings = JournalOpenings(self.journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        plan = CrossJournal._teardown_plan

        def cut(journal, *args):
            plan(journal, *args)
            raise OSError

        with patch.object(CrossJournal, "_teardown_plan", cut):
            self.assertEqual(35, g.turn("disable")[0])
        rows = self.journal.read_committed().records
        self.assertEqual(2, sum(r.get("phase") == "disable_started" for r in rows))
        self.assertEqual(0, g.turn("unpair", "--pair-id", later)[0])
        self.assertEqual("compacted", self.journal.compact(Capability("L", verb="compact"))["state"])
        for _ in range(3):
            self.assertEqual(0, g.turn("disable")[0])
            prior, receipt = (r for r in self.journal.read_committed().records if r["kind"] == "cross_teardown_receipt")
            self.assertEqual(["1" * 32], [n["pair_id"] for n in prior["notices"]])
            self.assertEqual(sorted(["configuration", "unit", "ballast", "gate", "sentinel", "anchor",
                                     "store-intents", "pair:" + old, "pair:" + later, "pair:" + live]),
                             [i["item"] for i in receipt["items"]])
            self.assertEqual([{"pair_id": p, "outcome": "UNKNOWN"} for p in (live, later)], receipt["notices"])

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_disable_rejects_uncertain_membership_before_inventory(self, _):
        from unittest.mock import Mock
        from floati.cross_journal import CrossJournal
        from floati.errors import ProtocolRefusal

        self.pair("3")
        with patch.object(CrossJournal, "_teardown_plan", side_effect=OSError):
            self.assertEqual(35, self.g.turn("disable")[0])
        rows = list(self.journal.read_committed().records)
        start = next(r for r in rows if r.get("phase") == "enable_started")
        from floati.cross_coordinates import semantic
        index = next(i for i, r in enumerate(rows) if r["kind"] == "cross_pair_active")
        pair = rows[index]
        for bad in (rows[:index] + rows[index+1:], rows[:index] + [pair] + rows[index:], rows + [rows[-1]],
                    *[rows[:index] + [dict(pair, **change)] + rows[index+1:] for change in
                      (dict(enable_generation=True), dict(enable_id="0" * 32), dict(pair_id="bad"),
                       dict(trust_head="0" * 64))]):
            with self.subTest(length=len(bad)):
                effects = Mock()
                effects.inventory.return_value = {"pair:" + pair["pair_id"]: "a" * 64}
                with self.assertRaises(ProtocolRefusal):
                    self.journal._teardown_plan(semantic(start), bad, effects, None)
                self.assertFalse(effects.inventory.called)

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_saved_removals_are_not_recipients_and_growth_stays_pending(self, _):
        from unittest.mock import Mock
        from floati.cross_coordinates import semantic
        from floati.cross_journal import CrossJournal
        from floati.errors import ProtocolRefusal

        with patch.object(CrossJournal, "_teardown_plan", side_effect=OSError):
            self.assertEqual(35, self.g.turn("disable")[0])
        rows = self.journal.read_committed().records
        start = semantic(rows[0])
        extras = {f"pair:{i:032x}": "a" * 64 for i in range(1, 153)}
        extras.update({"store-intents": "b" * 64, "plan-resource": "c" * 64})
        effects = Mock()
        effects.inventory.return_value = dict(extras, another="d" * 64)
        with self.assertRaises(ProtocolRefusal):
            self.journal._teardown_plan(start, rows, effects, None)
        effects.inventory.return_value = extras
        proofs, notices = self.journal._teardown_plan(start, rows, effects, None)
        self.assertEqual(159, len(proofs))
        self.assertEqual([], notices)
        self.assertEqual(extras, {k: proofs[k] for k in extras})
        effects.inventory.return_value = {}
        self.assertEqual((proofs, []), self.journal._teardown_plan(start, rows, effects, None))
        effects.inventory.return_value = {"plan-resource": "e" * 64}
        with self.assertRaises(ProtocolRefusal):
            self.journal._teardown_plan(start, rows, effects, None)
        self.assertFalse(any(r["kind"] == "cross_teardown_receipt" for r in self.journal.read_committed().records))

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_notice_bound_precedes_inventory_even_with_room_for_all_removals(self, _):
        from unittest.mock import Mock
        from floati.cross_coordinates import semantic, trust_step_head
        from floati.cross_journal import CrossJournal
        from floati.errors import ProtocolRefusal

        self.pair("4")
        with patch.object(CrossJournal, "_teardown_plan", side_effect=OSError):
            self.assertEqual(35, self.g.turn("disable")[0])
        rows = list(self.journal.read_committed().records)
        start = semantic(rows[0])
        original, stop = rows[-2:]
        self.assertEqual("cross_pair_active", original["kind"])
        # Synthetic replay input only. The live writer never admits a 65th active pair.
        for count in (65, 64):
            scope = rows[:-2]
            previous = original["prev_trust_digest"]
            keys = [f"{n:032x}" for n in range(count, 0, -1)]
            for offset, pair in enumerate(keys):
                row = dict(original, pair_id=pair, id="cross-pair-active-" + pair,
                           trust_count=original["trust_count"] + offset, prev_trust_digest=previous)
                previous = row["trust_head"] = trust_step_head(row, previous, row["trust_count"])
                scope.append(row)
            final = dict(stop, trust_count=original["trust_count"] + count, prev_trust_digest=previous)
            final["trust_head"] = trust_step_head(final, previous, final["trust_count"])
            scope.append(final)
            effects = Mock()
            effects.inventory.return_value = {"pair:" + p: "d" * 64 for p in keys}
            if count == 65:
                with self.assertRaises(ProtocolRefusal):
                    self.journal._teardown_plan(start, scope, effects, None)
                self.assertFalse(effects.inventory.called)
            else:
                _, notices = self.journal._teardown_plan(start, scope, effects, None)
                self.assertEqual(sorted(keys), notices)

    def mixed(self, earlier_first):
        old, old_dir = self.restore("1" if earlier_first else "9", earlier=True)
        current, current_dir = self.restore("5")
        live, live_dir = self.pair("7", "kept")
        self.compact()
        return old, current, live, old_dir, current_dir, live_dir

    def copy(self, result, pair):
        return self.g.case.pair_row(result, pair)["copy"]

    def repair(self, text, code=0):
        """Use the real outside-seat check, intent admission, maintenance exclusion and repair."""
        argv = self.g.capture(text, "status", "--repair")
        g = self.g
        out = StringIO()
        adapter = self.backend.store(g.root)
        with g.case.backend(g.root, g.store), redirect_stdout(out),\
                patch.object(cross_keystore.SecretServiceStore, "probe", return_value=adapter) as linux,\
                patch.object(cross_keystore.KeychainStore, "probe", return_value=adapter) as mac,\
                patch.object(cross_keystore, "_trusted_client", side_effect=lambda path, *_: path == self.backend.helper),\
                patch.object(adapter, "noninteractive", "fixture"):
            self.assertEqual(code, main(argv))
        self.assertEqual(int(code == 0), linux.call_count + mac.call_count)
        result = json.loads(out.getvalue())["evidence"]
        if code:
            self.assertEqual("cross_human_act_unavailable", result["code"])
        else:
            self.assertEqual("confirmed_absent", result["repair"]["staging"])
        return result

    def context(self, kind):
        if kind == "declared":
            (self.workspace / SEAT_MARKER).touch()
        elif kind in ("mapped", "indeterminate"):
            path = self.home / WORKSPACE_MAP_RELATIVE
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(encode_workspace_map(self.home.name, [
                {"workspace": str(self.workspace), "node_id": "fixture"},
            ]) if kind == "mapped" else b"{}")

    def check_repair_only(self, earlier_first):
        old, current, live, a, b, c = self.mixed(earlier_first)
        anchor = self.g.store.anchor.read()
        with patch.object(self.journal.__class__, "read_committed", autospec=True,
                          side_effect=self.journal.__class__.read_committed) as read,\
                patch.object(installed.PairMaterial, "observe", autospec=True,
                             side_effect=installed.PairMaterial.observe) as observe,\
                patch.object(cross_optin, "_seat_context", wraps=cross_optin._seat_context) as context:
            code, status = self.g.turn("status")
        self.assertEqual(0, code)
        self.assertEqual(1, read.call_count)
        self.assertEqual(sorted((current, old, live)), [call.args[1] for call in observe.call_args_list])
        self.assertNotIn("floati cross disable", json.dumps(status))
        self.assertEqual(1, context.call_count)
        for pair in (old, current):
            self.g.capture(self.copy(status, pair), "status", "--repair")
        repaired = self.repair(self.copy(status, current))
        self.assertTrue(self.g.store.anchor.read() == anchor)
        self.assertFalse(a.exists())
        self.assertFalse(b.exists())
        self.assertTrue((c / "key.pem").is_file())
        self.assertEqual("published", self.g.case.pair_row(repaired, live)["state"])
        self.assertEqual("confirmed_absent", repaired["repair"]["pairs"][current]["files"])
        self.assertEqual("confirmed_absent", repaired["repair"]["pairs"][old]["files"])

    def test_earlier_first(self):
        self.check_repair_only(True)

    def test_earlier_last(self):
        self.check_repair_only(False)

    def test_current_only_and_measured_absence_of_prior_material(self):
        _, old = self.restore("1", earlier=True)
        shutil.rmtree(old)
        pair, folder = self.restore("5")
        live, kept = self.pair("7", "kept")
        code, status = self.g.turn("status")
        self.assertEqual(0, code)
        text = self.copy(status, pair)
        self.g.capture(text, "status", "--repair")
        result = self.g.dispatch(self.g.capture(text, "disable"))
        self.assertEqual("complete", result["state"])
        self.assertFalse(folder.exists())
        self.assertFalse(kept.exists())
        self.assertIn(live, [row["pair_id"] for row in result["pairs_ended"]])

    def test_unknown_prior_files_cannot_establish_absence(self):
        old, folder = self.restore("9", earlier=True)
        (folder / "foreign").mkdir()
        current, _ = self.restore("5")
        code, status = self.g.turn("status")
        self.assertEqual(35, code)
        self.assertEqual("unknown", self.g.case.pair_row(status, old)["material"]["files"])
        self.assertIsNone(self.copy(status, old))
        self.g.capture(self.copy(status, current), "status", "--repair")
        self.assertNotIn("floati cross disable", json.dumps(status))

    def test_obstructing_gate_or_store_alone(self):
        old, folder = self.restore("9", earlier=True)
        shutil.rmtree(folder)
        current, _ = self.restore("5")
        observe = installed.PairMaterial.observe
        for part in ("gate", "store_item"):
            def remaining(material, pair):
                result = observe(material, pair)
                if pair == old:
                    result[part] = "present"
                return result

            with self.subTest(part=part), patch.object(installed.PairMaterial, "observe", remaining):
                code, status = self.g.turn("status")
                self.assertEqual(0, code)
                self.g.capture(self.copy(status, current), "status", "--repair")
                self.assertNotIn("floati cross disable", json.dumps(status))

    def test_declared_mapped_and_indeterminate_operator(self):
        old, folder = self.restore("1", earlier=True)
        current, _ = self.restore("5")
        outside = self.g.turn("status")[1]
        text = self.copy(outside, old)
        for kind in ("indeterminate", "mapped", "declared"):
            with self.subTest(kind=kind):
                self.context(kind)
                before = self.g.store.anchor.read()
                code, status = self.g.turn("status")
                self.assertEqual(0, code)
                self.assertEqual(guidance.FACT, self.copy(status, old))
                self.assertEqual(guidance.FACT, self.copy(status, current))
                self.repair(text, code=20)
                self.assertTrue(folder.exists())
                self.assertTrue(before == self.g.store.anchor.read())

    def test_historical_only_in_declared_seat(self):
        pair, _ = self.restore("1", earlier=True)
        self.context("declared")
        code, status = self.g.turn("status")
        self.assertEqual(0, code)
        self.assertEqual(guidance.FACT, self.copy(status, pair))

    def test_copied_repair_refusal_names_the_action_and_map(self):
        from tests.cross_journal_harness import snapshot

        g = self.g
        pair, folder = self.restore("5")
        issued = self.copy(g.turn("status")[1], pair)
        path = g.home / WORKSPACE_MAP_RELATIVE
        for kind, reason in (("declared", "declared seat"), ("mapped", "mapped waiter"),
                             ("indeterminate", "cannot be read"), ("unreadable", "cannot be read")):
            if kind == "unreadable":
                path.unlink()
                path.mkdir()
            else:
                self.context(kind)
            self.assertIn(reason, cross_optin._seat_context(g.root, Path.cwd()))
            self.assertEqual(0, g.turn("status")[0])
            code, enable = g.turn("enable")
            self.assertEqual((20, "Run enable in your own terminal outside a seat workspace."),
                             (code, enable["detail"]))
            before = snapshot(g.case.directory), g.store.anchor.read()
            with patch.object(cross_optin, "_seat_context", wraps=cross_optin._seat_context) as check,\
                    patch.object(installed, "_backend", side_effect=AssertionError("entered status")):
                result = self.repair(issued, code=20)
            self.assertEqual(1, check.call_count)
            self.assertTrue(before == (snapshot(g.case.directory), g.store.anchor.read()))
            self.assertTrue(folder.is_dir())
            with self.subTest(kind=kind, field="detail"):
                self.assertEqual("Floati could not confirm that you are outside a seat workspace. Repair did not start.",
                                 result["detail"])
            with self.subTest(kind=kind, field="remedy"):
                self.assertEqual("Run the same repair command in your own terminal outside all seat workspaces. "
                                 "If Floati cannot read the workspace map, restore access to it first.", result["remedy"])
            if kind == "declared":
                (self.workspace / SEAT_MARKER).unlink()
        path.rmdir()
        self.repair(issued)
        self.assertFalse(folder.exists())

    def test_unpair_and_status_name_only_measured_residue(self):
        g = self.g
        folder_fact = "This pair’s folder is still on this disk."
        data_fact = "Some data for this pair is still on this disk."
        key_fact = "This pair's key files are still on this disk."
        for digit, cut, entries, fact in (
            ("1", "rmdir", [], folder_fact),
            ("2", "token", ["token"], folder_fact),
            ("3", "first", ["cert.pem", "key.pem", "token"], key_fact),
            ("4", "store", None, data_fact),
        ):
            pair, folder = self.pair(digit)
            unlink, rmdir, store = os.unlink, os.rmdir, installed.PairMaterial._store

            def remove(name, *args, **kwargs):
                if (cut == "token" and name == "token") or (cut == "first" and name in ("cert.pem", "key.pem")):
                    raise OSError
                return unlink(name, *args, **kwargs)

            def finish(name, *args, **kwargs):
                if name == pair and cut == "rmdir":
                    raise OSError
                return rmdir(name, *args, **kwargs)

            def item(material, key, *, dispose):
                if cut == "store" and dispose:
                    return "unknown"
                return store(material, key, dispose=dispose)

            with patch.object(os, "unlink", remove), patch.object(os, "rmdir", finish),\
                    patch.object(installed.PairMaterial, "_store", item):
                code, result = g.turn("unpair", "--pair-id", pair)
            self.assertEqual((35, "revoked", "new"), (code, result["state"], result["reason"]))
            self.assertEqual(entries, sorted(p.name for p in folder.iterdir()) if folder.exists() else None)
            code, status = g.turn("status")
            self.assertEqual(0, code)
            row = g.case.pair_row(status, pair)
            self.assertEqual(dict(files="absent" if entries is None else "present", gate="absent",
                                  store_item="present" if entries is None else "absent"), row["material"])
            pronoun = "them" if cut == "first" else "it"
            text = (f"{fact} To try to remove {pronoun}, run\nfloati cross status --root {shlex.quote(str(g.home))} --repair\n"
                    "To turn off cross-machine for this folder and remove all its active pairings, run\n"
                    f"floati cross disable --root {shlex.quote(str(g.home))}")
            with self.subTest(cut=cut, surface="unpair"):
                self.assertEqual(text, result["copy"].split("there too. ")[-1])
            with self.subTest(cut=cut, surface="status"):
                self.assertEqual(text, row["copy"])
            repaired = self.repair(row["copy"])
            self.assertIsNone(self.copy(repaired, pair))
            self.assertEqual({"confirmed_absent"}, set(repaired["repair"]["pairs"][pair].values()))
            self.assertFalse(folder.exists())

    def test_historical_folder_and_current_files_keep_distinct_advice(self):
        old, folder = self.restore("1", earlier=True)
        for path in folder.iterdir():
            path.unlink()
        current, _ = self.restore("5")
        live, kept = self.pair("7", "kept")
        code, status = self.g.turn("status")
        self.assertEqual(0, code)
        repair = "\nfloati cross status --root " + shlex.quote(str(self.g.home)) + " --repair"
        fact = "This pair’s folder is still on this disk."
        with self.subTest(context="outside"):
            self.assertEqual(fact + " To try to remove it, run" + repair, self.copy(status, old))
        self.assertEqual(guidance.FACT + " To try to remove them, run" + repair, self.copy(status, current))
        self.context("declared")
        with self.subTest(context="seat"):
            self.assertEqual(fact, self.copy(self.g.turn("status")[1], old))
        (self.workspace / SEAT_MARKER).unlink()
        repaired = self.repair(self.copy(status, old))
        self.assertEqual("published", self.g.case.pair_row(repaired, live)["state"])
        self.assertTrue(kept.exists())
        self.assertFalse(folder.exists())

    def test_context_failure_is_local_to_the_advice(self):
        current, _ = self.restore("5")
        for exc in (OSError(), RuntimeError(), ValueError()):
            with self.subTest(error=type(exc)), patch.object(cross_optin, "_seat_context", side_effect=exc):
                code, status = self.g.turn("status")
                self.assertEqual(0, code)
                self.assertEqual(guidance.FACT, self.copy(status, current))

    def test_no_operator_lookup_without_candidate_advice(self):
        self.pair("7", "live")
        with patch.object(cross_optin, "_seat_context", side_effect=AssertionError("unneeded seat read")):
            self.assertEqual(0, self.g.turn("status")[0])
        pair, _ = self.restore("5")
        with patch.object(cross_optin, "_seat_context", side_effect=AssertionError("unbound advice")),\
                patch("floati.cross_coordinates.refold_trust", return_value=None):
            self.assertEqual(guidance.FACT, self.copy(self.g.turn("status")[1], pair))

    def cut_finished_stop(self):
        from floati.cross_journal import Storage

        unlink = Storage.unlink

        def cut(storage, name):
            if name == "closeout.inventory":
                raise OSError
            unlink(storage, name)

        with patch.object(Storage, "unlink", cut):
            self.assertEqual(35, self.g.turn("disable")[0])
        receipt, finish = self.journal.inspect_disk().records[-2:]
        self.assertEqual(("complete", "disable_complete"), (receipt["outcome"], finish["phase"]))
        plan = self.g.cross / "closeout.inventory"
        self.assertTrue(plan.is_file())
        return plan

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_enable_retires_finished_plan_before_next_shutdown(self, _):
        plan = self.cut_finished_stop()
        self.assertEqual(0, self.g.turn("enable")[0])
        gone = not plan.exists()
        attempts = [self.g.turn("disable")[0] for _ in range(2)]
        self.assertEqual((True, [0, 0]), (gone, attempts))

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_enable_preserves_unproved_plan(self, _):
        plan = self.cut_finished_stop()
        saved = plan.read_bytes()
        self.assertEqual(0, self.g.turn("disable")[0])
        self.assertEqual(0, self.g.turn("enable")[0])
        self.cut_finished_stop()
        before = self.journal.inspect_disk().records
        for bad in (saved[:-1], saved):
            plan.write_bytes(bad)
            code, result = self.g.turn("enable")
            self.assertEqual(35, code)
            self.assertEqual(["floati", "cross", "disable", "--root", str(self.home)], result["retry"])
            self.assertEqual(bad, plan.read_bytes())
            self.assertEqual(before, self.journal.inspect_disk().records)

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_receipt_alone_cannot_retire_the_shutdown_plan(self, _):
        from floati.cross_journal import CrossJournal
        from floati.errors import ProtocolRefusal

        execute = CrossJournal._execute_closeout_step

        def cut(journal, capability, candidate):
            if candidate.get("phase") == "disable_complete":
                raise OSError
            return execute(journal, capability, candidate)

        with patch.object(CrossJournal, "_execute_closeout_step", cut):
            self.assertEqual(35, self.g.turn("disable")[0])
        plan = self.g.cross / "closeout.inventory"
        saved = plan.read_bytes()
        before = self.journal.inspect_disk().records
        self.assertEqual(("cross_teardown_receipt", "complete"), (before[-1]["kind"], before[-1]["outcome"]))
        self.assertFalse(any(row.get("phase") == "disable_complete" for row in before))

        # The CLI refuses a new enable earlier. Exercise retirement itself
        # against the actual interrupted prefix under journal exclusion.
        start = cross_optin._latest_start(before)
        with self.journal._lock(exclusive=True):
            _, _, _, scope = self.journal._teardown_prefix(start)
            with self.assertRaisesRegex(ProtocolRefusal, "cross_closeout_unproved"):
                self.journal._retire_teardown_plan(start, scope)
        self.assertEqual(saved, plan.read_bytes())
        self.assertEqual(before, self.journal.inspect_disk().records)
        self.assertEqual(0, self.g.turn("disable")[0])
        self.assertFalse(plan.exists())
        self.assertEqual("disable_complete", self.journal.inspect_disk().records[-1]["phase"])

    def test_restored_abort_cannot_block_the_next_connection(self):
        from floati import cross_reserve
        from tests.test_cross_connections import small_room

        openings = JournalOpenings(self.journal)
        opening = openings.open("S")
        openings.close(opening)
        restored = self.g.cross / "staging" / opening.token
        restored.mkdir(mode=0o700, parents=True)
        capability = Capability("I", verb="endpoint_start")
        with small_room(rows=1), patch.object(self.journal, "_verify_endpoint", return_value="stdio"),\
                patch("floati.cross_installed.observe_stdio", return_value="inert"):
            self.journal.register_stdio(capability, "first", owner=object())
            second = self.journal.register_stdio(capability, "second", owner=object())
        rows = self.journal.read_committed(require_settled=True).records
        self.assertEqual([second], [r["id"] for r in rows if cross_reserve.is_connection(r)])
        self.assertFalse(any(r.get("ceremony_token") == opening.token for r in rows))
        self.assertTrue(restored.is_dir())

    def test_abort_syncs_staging_after_removal_before_confirming_absence(self):
        from floati.cross_pair_material import InstalledPairMaterial

        material = InstalledPairMaterial(self.g.root, self.g.store)
        opening = JournalOpenings(self.journal).open("S")
        with material.exclusive():
            staged = material.staging / opening.token
            staged.mkdir(mode=0o700)

            def fail_sync(fd):
                self.assertTrue(os.path.samestat(os.fstat(fd), material.staging.stat()))
                self.assertFalse(staged.exists())
                raise OSError("sync failed")

            with patch("os.fsync", side_effect=fail_sync) as sync:
                self.assertEqual("unknown", material.discard_staged(opening))
                sync.assert_called_once()
            with patch("os.fsync", wraps=os.fsync) as retry:
                self.assertEqual("confirmed_absent", material.discard_staged(opening))
                retry.assert_called_once()

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_disable_keeps_closed_staging_through_compaction(self, _):
        import fcntl

        g = self.g
        openings = JournalOpenings(self.journal)
        for _ in range(4):
            openings.close(openings.open("S"))
        staged = g.case.crashed_ceremony(g.root, g.store)
        foreign = staged.parent / ("0" * 32)
        foreign.mkdir(mode=0o700)
        fd = os.open(staged.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(35, g.turn("disable")[0])
            self.assertEqual("disabled", self.journal.inspect_disk().records[-1]["cause"])
            self.assertEqual("compacted", self.journal.compact(Capability("L", verb="compact"))["state"])
            self.assertTrue(staged.exists())
        finally:
            os.close(fd)
        code, result = g.turn("disable")
        self.assertEqual((0, "complete", False, True),
                         (code, result["physical_teardown"], staged.exists(), foreign.exists()))

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_disable_sees_restored_staging_of_compacted_pair(self, _):
        _, folder = self.pair("5")
        staged = self.g.cross / "staging" / (folder / "token").read_text(encoding="ascii")
        self.compact()
        staged.mkdir(mode=0o700)
        note = staged / "notes.txt"
        note.write_bytes(b"unidentified")
        code, result = self.g.turn("disable")
        self.assertEqual((35, "pending"), (code, result["physical_teardown"]))
        self.assertFalse(any(r["kind"] == "cross_teardown_receipt" for r in self.journal.inspect_disk().records))
        self.assertEqual(b"unidentified", note.read_bytes())
        note.unlink()
        staged.rmdir()
        self.assertEqual(0, self.g.turn("disable")[0])

        # A restored folder can also belong to a pair from an earlier enable.
        self.assertEqual(0, self.g.turn("enable")[0])
        staged.mkdir(mode=0o700)
        note.write_bytes(b"unidentified")
        self.assertEqual(35, self.g.turn("disable")[0])
        self.assertEqual(1, sum(r["kind"] == "cross_teardown_receipt" for r in self.journal.inspect_disk().records))
        self.assertEqual(b"unidentified", note.read_bytes())
        note.unlink()
        staged.rmdir()
        self.assertEqual(0, self.g.turn("disable")[0])

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_last_pairing_reserves_shutdown_before_open_and_activation(self, _):
        from floati.errors import ProtocolRefusal
        from tests.cross_pair_fixtures import seed_activation

        g = self.g
        journal, _ = cross_optin._journal(
            g.root, g.store, g.case.installed(g.store, g.root), approve=lambda *_: False,
            prove_pair_material=lambda record, *, phase: True, utc_day=lambda: day)
        openings = JournalOpenings(journal)
        with patch.object(g.case, "journal", return_value=journal):
            for index in range(150):
                day = f"2026-01-{1 + index // 32:02d}"
                pair, _ = g.case.paired(g.root, g.store, "reused", pair_id=f"{index:032x}")
                self.assertEqual(0, g.turn("unpair", "--pair-id", pair)[0])
            old, _ = self.restore("9")
            detail = "This root has used all 152 pairing places, counting any attempts that never finished."
            last = openings.open("S", require_attended=True)
            before = journal.inspect_disk().records
            try:
                extra = openings.open("T", require_attended=True)
            except ProtocolRefusal as exc:
                self.assertEqual("cross_pair_capacity", exc.code)
                self.assertEqual(detail, exc.detail)
                self.assertEqual(before, journal.inspect_disk().records)
                # Model a second opening already admitted by an older writer.
                with patch("floati.cross_journal.MAX_TEARDOWN_ITEMS", 161, create=True):
                    extra = openings.open("T", require_attended=True)
            else:
                with self.subTest(stage="last slot"):
                    self.fail("two openings admitted for the last place")
            activate = journal.activate_pair

            def checked(capability, record, *, prepare):
                return activate(capability, record, prepare=lambda _: self.fail("prepared beyond the limit"))

            with self.subTest(stage="activation"), patch.object(journal, "activate_pair", checked):
                with self.assertRaisesRegex(ProtocolRefusal, "cross_pair_capacity"):
                    seed_activation(journal, extra, "a" * 32, "other")
            openings.close(extra)
            openings.close(last)
            live, _ = self.pair("5")
            self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"))["state"])
            with self.subTest(stage="full"):
                with self.assertRaises(ProtocolRefusal) as caught:
                    openings.open("S", require_attended=True)
                self.assertEqual("cross_pair_capacity", caught.exception.code)
                self.assertEqual(detail, caught.exception.detail)
                self.assertEqual("Existing pairs still work. To pair again, disable and re-enable cross-machine use. "
                                 "That removes every pair.", caught.exception.remedy)
            code, status = g.turn("status")
            self.assertEqual((0, "published"), (code, g.case.pair_row(status, live)["state"]))
            disable = shlex.join(["floati", "cross", "disable", "--root", str(g.home)])
            self.assertIn(disable, self.copy(status, old).splitlines())
            self.assertIn(disable, self.interrupted_unpair(live).splitlines())
            code, done = g.turn("disable")
            self.assertEqual((0, 159), (code, len(done["receipt"]["items"])))
            self.assertEqual(0, g.turn("enable")[0])
            self.pair("7")

    def test_cleanup_uses_all_activations_in_this_enable(self):
        g = self.g
        # The same quota that admits opening 32 requires a new UTC day for 33.
        journal, _ = cross_optin._journal(
            g.root, g.store, g.case.installed(g.store, g.root), approve=lambda *_: False,
            prove_pair_material=lambda record, *, phase: True, utc_day=lambda: day)
        disable = shlex.join(["floati", "cross", "disable", "--root", str(g.home)])
        repair = shlex.join(["floati", "cross", "status", "--root", str(g.home), "--repair"])
        with patch.object(g.case, "journal", return_value=journal):
            for index in range(62):
                day = "2026-01-01" if index < 32 else "2026-01-02"
                pair, _ = g.case.paired(g.root, g.store, "reused", pair_id=f"{index:032x}")
                self.assertEqual(0, g.turn("unpair", "--pair-id", pair)[0])
            old, _ = self.restore("9")
            live, folder = self.pair("5")
            self.assertIn(disable, self.copy(g.turn("status")[1], old).splitlines())
            self.assertIn(disable, self.interrupted_unpair(live).splitlines())
            # Finish disposing the 64th pair. Only the restored 63rd is left.
            self.assertEqual(0, g.turn("unpair", "--pair-id", live)[0])
            self.assertFalse(folder.exists())
            day = "2026-01-03"
            live, _ = self.pair("7")
            self.journal = journal
            self.compact()
        code, status = g.turn("status")
        self.assertEqual((0, "published"), (code, g.case.pair_row(status, live)["state"]))
        self.assertIn(repair, self.copy(status, old).splitlines())
        with self.subTest(surface="status"):
            self.assertIn(disable, self.copy(status, old).splitlines())
        text = self.interrupted_unpair(live)
        self.assertIn(repair, text.splitlines())
        with self.subTest(surface="unpair"):
            self.assertIn(disable, text.splitlines())
        g.held()
        with self.subTest(surface="stop retry"):
            self.assertNotIn(disable, g.turn("status")[1]["stop"])
        self.context("declared")
        self.assertEqual(guidance.FACT, self.copy(g.turn("status")[1], old))

    @patch("floati.cross_installed.tcp_listeners_absent", return_value=True)
    def test_fresh_retry_after_all_pairs_were_removed(self, _):
        from dataclasses import replace
        from floati.cross_journal import CrossJournal
        from floati.cross_stop import board_stop
        from tests.cross_journal_harness import snapshot
        from tests.test_cross_stop import CONDITION, INVENTORY, NOTICE_UNKNOWN, PENDING, UNKNOWN

        g = self.g
        journal, _ = cross_optin._journal(
            g.root, g.store, g.case.installed(g.store, g.root), approve=lambda *_: False,
            prove_pair_material=lambda record, *, phase: True, utc_day=lambda: day)
        ids = [f"{i:032x}" for i in range(1, 66)]
        with patch.object(g.case, "journal", return_value=journal):
            for index, key in enumerate(ids):
                day = f"2026-01-{1 + index // 32:02d}"
                pair, _ = g.case.paired(g.root, g.store, "reused", pair_id=key)
                self.assertEqual(0, g.turn("unpair", "--pair-id", pair)[0])
        held = g.held()
        command = shlex.join(held["retry"])
        view = journal.read_committed(require_settled=True)
        self.assertEqual(1, sum(r.get("phase") == "disable_started" for r in view.records))
        before = snapshot(g.cross)
        with patch.object(CrossJournal, "read_committed", autospec=True,
                          side_effect=CrossJournal.read_committed) as reads,\
                patch.object(installed.PairMaterial, "observe", autospec=True,
                             side_effect=installed.PairMaterial.observe) as seen,\
                patch.object(CrossJournal, "_teardown_plan", side_effect=AssertionError("plan on read")):
            code, status = g.turn("status")
        self.assertEqual((0, 1, ids), (code, reads.call_count, [c.args[1] for c in seen.call_args_list]))
        self.assertEqual(before, snapshot(g.cross))
        self.assertEqual(65, len(status["pairs"]))
        self.assertTrue(all(p["state"] == "revoked" and set(p["material"].values()) == {"absent"}
                            for p in status["pairs"]))
        lines = status["stop"]
        for line in (PENDING, "Next step — receipt.", UNKNOWN, INVENTORY, NOTICE_UNKNOWN):
            self.assertIn(line, lines)
        self.assertIn(command, board_stop(g.root))
        with self.subTest(surface="fresh"):
            self.assertEqual(list(board_stop(g.root)), lines)
            self.assertEqual([CONDITION, command], lines[-3:-1])

        def withheld():
            self.assertNotIn(command, g.turn("status")[1].get("stop", []))

        with patch.object(CrossJournal, "read_committed", return_value=replace(view, pending=True)):
            withheld()
        with patch.object(installed.PairMaterial, "_store", return_value="unknown"):
            withheld()
        with patch.object(installed.PairMaterial, "_gate", return_value="present"):
            withheld()
        with patch("floati.cross_coordinates.refold_trust", return_value=None):
            withheld()
        with patch.object(cross_keystore.SecretServiceStore, "probe") as adapter,\
                patch.object(cross_keystore.KeychainStore, "probe", adapter):
            adapter.return_value.qualified.return_value.settle_leftovers.return_value = {}
            self.assertNotIn(command, g.turn("status", "--repair")[1]["stop"])

        self.assertIn(command, lines)
        argv = shlex.split(lines[lines.index(CONDITION) + 1])
        self.assertEqual(["floati", "cross", "disable", "--root", str(g.home)], argv)
        out = StringIO()
        with g.case.backend(g.root, g.store), redirect_stdout(out):
            self.assertEqual(0, main(argv[1:]))
        receipt = json.loads(out.getvalue())["evidence"]["receipt"]
        expected = ["anchor", "configuration", "ballast", "unit", "gate", "sentinel", "store-intents"]
        self.assertEqual(sorted(expected + ["pair:" + key for key in ids]), [i["item"] for i in receipt["items"]])
        self.assertEqual([], receipt["notices"])
        self.assertEqual(1, sum(r["kind"] == "cross_teardown_receipt" for r in journal.read_committed().records))
        code, after = g.turn("status")
        self.assertEqual((0, False, "Cross-machine is off for this folder."), (code, after["pending"], after["copy"]))
        self.assertNotIn(command, after["stop"])

    def interrupted_unpair(self, current=None):
        if current is None:
            current, _ = self.pair("5")
        files = installed.PairMaterial._files

        def interrupted(material, key, *, dispose):
            self.assertEqual(current, key)
            return "unknown" if dispose else files(material, key, dispose=False)

        with patch.object(installed.PairMaterial, "_files", interrupted):
            code, row = self.g.turn("unpair", "--pair-id", current)
        self.assertEqual((35, "revoked", "new"), (code, row["state"], row["reason"]))
        return row["copy"]

    def test_unpair_does_not_probe_the_other_generation(self):
        _, old = self.restore("1", earlier=True)
        text = self.interrupted_unpair()
        self.assertNotIn("floati cross disable", text)
        self.repair(text)
        self.assertFalse(old.exists())

    def test_unpair_has_no_proof_of_earlier_absence(self):
        _, old = self.restore("1", earlier=True)
        shutil.rmtree(old)
        text = self.interrupted_unpair()
        self.g.capture(text, "status", "--repair")
        self.assertNotIn("floati cross disable", text)
        # Ordinary status now has all observations, including positive absence.
        code, status = self.g.turn("status")
        self.assertEqual(0, code)
        self.g.capture(self.copy(status, "5" * 32), "disable")

    def test_unpair_copy_requires_explicit_advice(self):
        files = installed._ObservedMaterial("absent", ("key.pem",), "absent")
        values = ("revoked", "new", "5" * 32, "local", False, self.g.root, files)
        with patch.object(cross_optin, "_seat_context", side_effect=AssertionError("formatter read context")):
            self.assertTrue(installed.unpair_copy(*values).endswith(guidance.FACT))
            repair = installed.unpair_copy(*values, cleanup="repair")
            self.assertNotIn("floati cross disable", repair)
            self.g.capture(repair, "status", "--repair")

    def test_unpair_in_seat(self):
        self.context("declared")
        text = self.interrupted_unpair()
        self.assertTrue(text.endswith(guidance.FACT))
        self.assertNotIn("floati cross", text)
