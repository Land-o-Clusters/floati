"""Whole-artifact controls for stop guidance and first watch coverage."""
from contextlib import redirect_stdout
import ctypes
from dataclasses import replace
from io import StringIO
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from floati import cross_optin, cross_pair_installed as installed, tui, tui_render
from floati.cli import main
from floati.cross_authority import Capability
from floati.cross_journal import CrossJournal
from floati.cross_keystore import Observation, ReadOutcome
from floati.cross_pair_storage import JournalOpenings, UnpairReceipt
from floati.errors import ProtocolRefusal
from tests import test_cross_optin as fixtures, test_cross_stop as stop, test_host_watch_binding_gap as binding

FACT = "This pair’s key files are still on this disk."
UNPROVED = "Floati could not confirm that other machines are refused."
COMPACT = "State unknown. Run the same board command with --no-animation."
SHORT = "Run board again with --no-animation."


class VerifiedStatusTests(unittest.TestCase):
    def setUp(self):
        self.g = GuidanceTests()
        self.g.setUp()
        self.addCleanup(self.g.doCleanups)
        self.case, self.root, self.store = self.g.case, self.g.root, self.g.store
        self.journal = self.case.journal(self.root, self.store)

    def pair(self, label="local", role="S"):
        return self.case.paired(self.root, self.store, label, role=role)

    def row(self, pair, repair=False):
        args = ("--repair",) if repair else ()
        with patch.object(cross_optin, "repair_store", return_value={}) as maintenance:
            code, status = self.g.turn("status", *args)
        self.assertEqual(int(repair), maintenance.call_count)
        self.assertEqual(0, code)
        row = self.case.pair_row(status, pair)
        self.assertEqual(dict.fromkeys(("store_item", "files", "gate"), "present"), row["material"])
        self.assertEqual("published", row["state"])
        return row

    def short(self, pair):
        return f'Paired here with "local". This machine has no saved answer from the other one.\nPair ID: {pair}'

    def test_empty_and_marker_only_are_still_present(self):
        pair, _ = self.pair()
        folder = self.g.cross / "pairs" / pair
        for path in folder.iterdir():
            path.unlink()
        for marker in (False, True):
            if marker:
                (folder / "token").touch(mode=0o600)
            with self.subTest(marker=marker):
                self.assertEqual(self.short(pair), self.row(pair)["copy"])

    def test_identity_changes_only_advice_in_both_modes(self):
        from tests.cross_journal_harness import snapshot

        pair, owner = self.pair()
        before = snapshot(self.g.cross)
        full = self.case.one_sided("local", pair, shlex.quote(str(self.g.home)))
        with self.case.identity(self.root, self.store, owner) as (items, files, item, file):
            original, leaf = items[owner], files[owner]
            for repair in (False, True):
                with self.subTest(repair=repair):
                    healthy = self.row(pair, repair)
                    self.assertEqual(full, healthy["copy"])
                    short = dict(healthy, copy=self.short(pair))
                    files[owner] = replace(leaf, key_leaf_sha256="0" * 64)
                    self.assertEqual(short, self.row(pair, repair))
                    files[owner] = leaf
                    items[owner] = replace(original, binding=replace(original.binding, activation_sha256="0" * 64))
                    self.assertEqual(short, self.row(pair, repair))
                    items[owner] = None
                    self.assertEqual(short, self.row(pair, repair))
                    items[owner] = original
                    if not repair:
                        self.assertTrue(before == snapshot(self.g.cross))

    def test_reader_failure_stays_local_and_private(self):
        pair, owner = self.pair()
        other, good = self.pair("other")
        detail = "fixture read detail must stay local"
        for error in (OSError(detail), ProtocolRefusal("unavailable", detail), ValueError(detail)):
            with self.subTest(error=type(error).__name__), self.case.identity(
                    self.root, self.store, owner, good) as (items, files, item, file):
                def read(who):
                    if who == owner:
                        raise error
                    return items.get(who)
                item.side_effect = read
                code, result = self.g.turn("status")
                self.assertEqual(0, code)
                self.assertNotIn(detail, json.dumps(result))
                self.assertEqual(self.short(pair), self.case.pair_row(result, pair)["copy"])
                self.assertIn("You can keep it.", self.case.pair_row(result, other)["copy"])

    def test_compaction_uses_original_owner_once_for_the_batch(self):
        from floati.cross_pair_storage import PairEffects

        pair, owner = self.pair()
        second, other = self.pair("second")
        openings = JournalOpenings(self.journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        self.assertEqual("compacted", self.journal.compact(Capability("L", verb="compact"))["state"])
        view = self.journal.read_committed(require_settled=True)
        self.assertNotEqual(view.journal_id, owner.journal_id)
        expected = [self.journal.lookup_pair(p, view=view)["activation"] for p in sorted((pair, second))]
        calls = []
        require = PairEffects.require_record

        def observe(effects, original, record):
            self.assertTrue(effects.material.journal._exclusive_token() is not None)
            self.assertTrue(original == owner.journal_id)
            calls.append(record)
            return require(effects, original, record)

        with self.case.identity(self.root, self.store, owner, other) as (_, _, item, file),\
                patch.object(PairEffects, "require_record", observe),\
                patch.object(CrossJournal, "pair_journal_id", autospec=True,
                             side_effect=CrossJournal.pair_journal_id) as ids,\
                patch.object(CrossJournal, "read_committed", autospec=True,
                             side_effect=CrossJournal.read_committed) as reads:
            code, result = self.g.turn("status")
        self.assertEqual(0, code)
        for p in (pair, second):
            self.assertIn("You can keep it.", self.case.pair_row(result, p)["copy"])
        self.assertTrue(calls == expected)
        self.assertEqual((1, 2, 2, 2), (ids.call_count, reads.call_count, item.call_count, file.call_count))
        with self.case.identity(self.root, self.store, owner, other),\
                patch.object(CrossJournal, "pair_journal_id", side_effect=OSError("missing")):
            self.assertEqual(self.short(pair), self.row(pair)["copy"])

    def test_missing_part_skips_identity_even_with_a_positive_adapter(self):
        pair, owner = self.pair()
        folder = self.g.cross / "pairs" / pair
        folder.rename(self.case.directory / "saved")
        with self.case.identity(self.root, self.store, owner) as (_, _, item, file):
            code, status = self.g.turn("status")
        row = self.case.pair_row(status, pair)
        self.assertEqual((0, "absent", self.short(pair)), (code, row["material"]["files"], row["copy"]))
        self.assertEqual(0, item.call_count + file.call_count)

    def test_stop_before_revocation_withholds_advice(self):
        pair, owner = self.pair()
        self.g.held()
        self.assertTrue(any(r.get("phase") == "disable_started" for r in self.journal.read_committed().records))
        with self.case.identity(self.root, self.store, owner) as (_, _, item, file):
            self.assertEqual(self.short(pair), self.row(pair)["copy"])
            self.assertEqual(0, item.call_count + file.call_count)

    def test_change_during_observation_cancels_positive(self):
        pair, owner = self.pair()
        read = CrossJournal.read_committed
        for event in ("changed activation", "pending", "unavailable", "stop"):
            with self.subTest(event=event), self.case.identity(self.root, self.store, owner) as (_, _, item, file):
                def recheck(journal, **kwargs):
                    if file.called:
                        if event == "stop":
                            self.g.held()
                        elif event == "unavailable":
                            raise ProtocolRefusal("cross_publication_pending", "private")
                        else:
                            view = read(journal)
                            if event == "pending":
                                return replace(view, pending=True)
                            return replace(view, records=tuple(dict(r, label="changed")
                                           if r["kind"] == "cross_pair_active" else r for r in view.records))
                    return read(journal, **kwargs)
                with patch.object(CrossJournal, "read_committed", recheck):
                    self.assertEqual(self.short(pair), self.row(pair)["copy"])
                self.assertEqual(1, file.call_count)

    def test_no_identity_reads_for_seen_join_pending_or_earlier_enable(self):
        pair, owner = self.pair()
        joined, _ = self.pair("joined", "T")
        active = self.journal.lookup_pair(pair)["activation"]
        cap = Capability("A", verb="pair_show", ceremony_token=owner.ceremony_token)
        self.assertEqual("committed", self.journal.record_pair_seen(
            cap, active, verify_testimony=lambda _: True).status)
        with patch.object(CrossJournal, "pair_journal_id", side_effect=AssertionError("ineligible")):
            self.assertIn("last answered", self.row(pair)["copy"])
            self.assertIn("said it saved", self.row(joined)["copy"])
            view = self.journal.read_committed()
            with patch.object(CrossJournal, "read_committed", return_value=replace(view, pending=True)):
                code, status = self.g.turn("status")
                self.assertEqual(35, code)
                self.assertIsNone(self.case.pair_row(status, pair)["copy"])

        self.assertEqual(0, self.g.turn("disable")[0])
        self.assertEqual(0, self.g.turn("enable")[0])
        current, new = self.pair()
        self.assertNotEqual(new.enable_generation, owner.enable_generation)
        lookup = CrossJournal.lookup_pair
        for field in ("enable_id", "enable_generation"):
            def stale(journal, key, *, view):
                found = lookup(journal, key, view=view)
                if key == current:
                    found["activation"][field] = active[field]
                return found
            with self.subTest(field=field), patch.object(CrossJournal, "lookup_pair", stale),\
                    patch.object(CrossJournal, "pair_journal_id", side_effect=AssertionError("old enable")):
                self.assertEqual(self.short(current), self.row(current)["copy"])


class GuidanceTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.InstalledPairingTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.directory /= "Kim's fleet."
        self.case.directory.mkdir(mode=0o700)
        self.root, self.store = self.case.enabled()
        self.home = self.root.tenant_home
        self.cross = self.home / "cross"

    def turn(self, *args):
        with self.case.backend(self.root, self.store), patch.object(cross_optin, "confirm", return_value=True):
            return self.case.run_cli(self.root, *args)

    def held(self):
        with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=OSError):
            code, result = self.turn("disable")
        self.assertEqual(35, code)
        return result

    def restore_files(self, *, historical):
        pair, _ = self.case.paired(self.root, self.store, "reused")
        path = self.cross / "pairs" / pair
        copy = self.case.directory / pair
        shutil.copytree(path, copy)
        if historical:
            self.assertEqual(0, self.turn("disable")[0])
            self.assertEqual(0, self.turn("enable")[0])
        else:
            self.assertEqual(0, self.turn("unpair", "--pair-id", pair)[0])
        self.assertFalse(path.exists())
        shutil.copytree(copy, path)
        return pair, path

    def capture(self, copy, verb, *options, path=None, indent="", other=False):
        """Only expand an exact reviewed fixture line. The shell can call no Floati binary."""
        path = self.home if path is None else path
        expected = ["cross", verb, "--root", str(path), *options]
        command = 'floati cross status --root "$PWD"' if other else shlex.join(["floati", *expected])
        lines = [line for line in copy.split("\n") if line == indent + command]
        self.assertEqual([indent + command], lines)
        script = r"""floati() { printf '%s\0' "$@"; }
""" + lines[0]
        data = subprocess.check_output(["/bin/sh", "-c", script], cwd=path, env={"PATH": "/nonexistent"})
        captured = data.decode().split("\0")
        self.assertEqual(expected + [""], captured)
        return captured[:-1]

    def dispatch(self, argv, *, fixture=None):
        case, root, store = fixture or (self.case, self.root, self.store)
        out = StringIO()
        with case.backend(root, store), redirect_stdout(out), patch.object(cross_optin, "repair_store", return_value={}):
            self.assertEqual(0, main(argv))
        return json.loads(out.getvalue())["evidence"]

    def test_historical_files_and_actual_repair(self):
        old, path = self.restore_files(historical=True)
        kept, _ = self.case.paired(self.root, self.store, "reused")
        anchor = self.store.anchor.read()
        code, status = self.turn("status")
        self.assertEqual(0, code)
        row = self.case.pair_row(status, old)
        self.assertEqual(("revoked", "present"), (row["state"], row["material"]["files"]))
        self.assertIn(stop.EARLIER, status["stop"])
        self.assertFalse("floati cross disable" in json.dumps(status), "old pair recommends stopping the new enable")
        self.assertEqual(FACT + " To try to remove them, run\nfloati cross status --root "
                         + shlex.quote(str(self.home)) + " --repair", row["copy"])
        repaired = self.dispatch(self.capture(row["copy"], "status", "--repair"))
        self.assertFalse(path.exists())
        self.assertEqual("confirmed_absent", repaired["repair"]["pairs"][old]["files"])
        self.assertEqual("published", self.case.pair_row(repaired, kept)["state"])
        self.assertTrue(anchor == self.store.anchor.read())
        self.assertTrue((self.cross / "pairs" / kept / "key.pem").is_file())

    def test_current_and_earlier_after_compaction(self):
        old, old_path = self.restore_files(historical=True)
        current, current_path = self.restore_files(historical=False)
        journal = self.case.journal(self.root, self.store)
        openings = JournalOpenings(journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"))["state"])
        code, status = self.turn("status")
        self.assertEqual(0, code)
        earlier = self.case.pair_row(status, old)["copy"]
        present = self.case.pair_row(status, current)["copy"]
        self.capture(earlier, "status", "--repair")
        self.capture(present, "status", "--repair")
        self.assertNotIn("floati cross disable", earlier)
        self.assertNotIn("floati cross disable", json.dumps(status))
        # Without staging this simplified layout bypasses installed recovery.
        self.assertFalse((self.cross / "staging").exists())
        self.assertEqual(0, self.turn("disable")[0])
        self.assertTrue(old_path.is_dir())
        self.assertFalse(current_path.exists())

    def test_one_sided_local_and_conditional_other_folder(self):
        pair, owner = self.case.paired(self.root, self.store, "local")
        kept, _ = self.case.paired(self.root, self.store, "kept")
        with self.case.identity(self.root, self.store, owner):
            status = self.turn("status")[1]
        copy = self.case.pair_row(status, pair)["copy"]
        self.assertNotIn("floati cross", self.case.pair_row(status, kept)["copy"])
        self.assertIn("on the other machine, open a terminal in its enabled\n  Floati folder", copy)
        other = fixtures.InstalledPairingTests()
        other.setUp()
        self.addCleanup(other.doCleanups)
        root, store = other.enabled()
        peer, _ = other.paired(root, store, "separate")
        argv = self.capture(copy, "status", path=root.path, indent="    ", other=True)
        checked = self.dispatch(argv, fixture=(other, root, store))
        self.assertEqual([peer], [row["pair_id"] for row in checked["pairs"]])
        with self.assertRaises(AssertionError):
            self.capture(copy, "status", path=root.path, indent="  ")
        with self.assertRaises(AssertionError):
            self.capture(copy, "unpair", "--pair-id", kept, indent="  ")
        status = self.dispatch(self.capture(copy, "status", indent="  "))
        self.assertEqual("published", self.case.pair_row(status, pair)["state"])
        with patch("floati.cross_inbox.unfinished_of", return_value=2):
            result = self.dispatch(self.capture(copy, "unpair", "--pair-id", pair, indent="  "))
        self.assertTrue(result["copy"].endswith("there too. 2 messages from local were not acknowledged here. "
                                                "Floati no longer shows them."))
        self.assertEqual((pair, "revoked", "new"), (result["pair_id"], result["state"], result["reason"]))
        self.assertEqual("published", self.case.pair_row(self.turn("status")[1], kept)["state"])
        self.assertTrue((root.path / "cross" / "pairs" / peer / "key.pem").exists())

    def test_new_revocation_with_remaining_files_and_unfinished_messages(self):
        pair, _ = self.case.paired(self.root, self.store, "local")
        kept, _ = self.case.paired(self.root, self.store, "kept")
        files = installed.PairMaterial._files

        def interrupted(material, key, *, dispose):
            return "unknown" if dispose else files(material, key, dispose=False)

        with patch.object(installed.PairMaterial, "_files", interrupted),\
                patch("floati.cross_inbox.unfinished_of", return_value=2):
            code, result = self.turn("unpair", "--pair-id", pair)
        self.assertEqual((35, "revoked", "new", 2),
                         (code, result["state"], result["reason"], result["not_finished"]))
        copy = result["copy"]
        self.assertEqual("2 messages from local were not acknowledged here. Floati no longer shows them.",
                         copy.split("\n")[-1])
        self.capture(copy, "disable")
        before = self.case.pair_row(self.turn("status")[1], pair)["copy"]
        self.assertTrue(copy.endswith(before + "\n" + copy.split("\n")[-1]))
        repaired = self.dispatch(self.capture(copy, "status", "--repair"))
        self.assertEqual("confirmed_absent", repaired["repair"]["pairs"][pair]["files"])
        self.assertFalse((self.cross / "pairs" / pair).exists())
        self.assertEqual("published", self.case.pair_row(repaired, kept)["state"])

    def test_covered_and_incomplete_history_print_the_status_line(self):
        pair = "f" * 32
        code, absent = self.turn("unpair", "--pair-id", pair)
        self.assertEqual((0, "absent", "covered"), (code, absent["state"], absent["reason"]))
        self.assertEqual([], self.dispatch(self.capture(absent["copy"], "status"))["pairs"])
        journal = self.case.journal(self.root, self.store)
        openings = JournalOpenings(journal)
        for _ in range(3):
            openings.close(openings.open("S"))
        self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"))["state"])
        for activity in (False, None, True):
            with self.subTest(activity=activity), patch.object(installed, "_active_here", return_value=activity):
                code, unknown = self.turn("unpair", "--pair-id", pair)
                self.assertEqual((35, "unknown", "history_incomplete", activity),
                                 (code, unknown["state"], unknown["reason"], unknown["active_here"]))
                text = unknown["copy"]
                self.assertEqual(activity is False, "No pair with that ID is active here now." in text)
                self.assertEqual(activity is None, text.endswith("\nFloati cannot tell whether this pair is still active here."))
                self.assertEqual([], self.dispatch(self.capture(text, "status"))["pairs"])

    def test_conflict_offers_disable_for_this_folder(self):
        pair, _ = self.case.paired(self.root, self.store, "local")
        conflict = UnpairReceipt("conflict", pair, reason="still_active")
        with patch.object(installed, "unpair", return_value=conflict):
            code, result = self.turn("unpair", "--pair-id", pair)
        self.assertEqual((20, True, "still_active"), (code, result["active_here"], result["reason"]))
        self.assertTrue((self.cross / "pairs" / pair).is_dir())
        self.assertEqual("complete", self.dispatch(self.capture(result["copy"], "disable"))["state"])
        self.assertFalse((self.cross / "pairs" / pair).exists())

    def test_simple_and_invalid_leaf_preserve_every_character(self):
        case = fixtures.InstalledPairingTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        root, store = case.enabled()
        with case.backend(root, store):
            code, result = case.run_cli(root, "unpair", "--pair-id", "f" * 32)
        self.assertEqual(0, code)
        argv = self.capture(result["copy"], "status", path=root.path)
        self.assertEqual([], self.dispatch(argv, fixture=(case, root, store))["pairs"])

        # Formatting only. No direct home is constructed for the rejected name.
        leaf = self.home.parent / "fleet."
        leaf.mkdir(mode=0o700)
        fake = SimpleNamespace(path=leaf)
        pair = "f" * 32
        cleanup = installed.unpair_copy("revoked", "new", pair, "local", False, fake, {"files": "present"},
                                        cleanup="current")
        found = {"state": "published", "pair_id": pair, "activation": {"role": "S", "label": "local"}}
        present = dict.fromkeys(("store_item", "files", "gate"), "present")
        self.assertNotIn("floati cross", installed.status_copy(found, present, None, fake))
        choices = installed.status_copy(found, present, None, fake, verified=True)
        commands = ((cleanup, "", ("status", "--repair")), (cleanup, "", ("disable",)),
                    (choices, "  ", ("status",)), (choices, "  ", ("unpair", "--pair-id", pair)))
        with patch.object(cross_optin, "open_backend") as backend, patch.object(cross_optin, "repair_store") as repair:
            for text, indent, args in commands:
                with self.subTest(args=args), redirect_stdout(StringIO()) as output:
                    self.assertEqual(20, main(self.capture(text, *args, path=leaf, indent=indent)))
                    self.assertEqual("direct_home_tenant_invalid", json.loads(output.getvalue())["evidence"]["code"])
            backend.assert_not_called()
            repair.assert_not_called()
        self.assertEqual([], list(leaf.iterdir()))

    def test_unattributable_pair_has_no_command(self):
        pair, _ = self.restore_files(historical=False)
        journal = self.case.journal(self.root, self.store)
        view = journal.read_committed(require_settled=True)
        for key in ("enable_id", "enable_generation"):
            with self.subTest(key):
                rows = tuple({k: v for k, v in r.items() if k != key} if r["kind"] == "cross_pair_revoked"
                             else r for r in view.records)
                with patch.object(CrossJournal, "read_committed", return_value=replace(view, records=rows)):
                    self.assertEqual(FACT, self.case.pair_row(self.turn("status")[1], pair)["copy"])
        with patch.object(CrossJournal, "read_committed", return_value=replace(view, pending=True, state="pending")):
            code, pending = self.turn("status")
        self.assertEqual(35, code)
        self.assertIsNone(self.case.pair_row(pending, pair)["copy"])

    def test_replay_after_restoration_and_replacement(self):
        self.case.paired(self.root, self.store, "prior")
        code, first = self.turn("disable")
        self.assertEqual(0, code)
        saved = self.case.backup(self.root, "earlier")
        for state in ("repeat", "restored"):
            if state == "restored":
                self.assertEqual(0, self.turn("enable")[0])
                self.assertEqual(0, self.turn("disable")[0])
                self.case.restore(self.root, saved)
            with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=AssertionError("remeasured")):
                code, reply = self.turn("disable")
            self.assertEqual((0, "confirmed"), (code, reply["independent_denial"]))
            self.assertTrue(first["receipt"] == reply["receipt"])
            self.assertEqual("Cross-machine is off for this folder.", reply["copy"])
            self.assertNotIn(stop.UNKNOWN, reply["stop_detail"])
            self.assertIn(stop.FINISHED, reply["stop_detail"])
            self.assertIn(stop.NOTICE, reply["stop_detail"])
            with self.subTest(state):
                self.assertIn(stop.DENIAL, reply["stop_detail"])
                self.assertNotIn(UNPROVED, reply["stop_detail"])
        self.assertEqual(0, self.turn("enable")[0])
        self.case.restore(self.root, saved)
        code, disputed = self.turn("disable")
        self.assertEqual(35, code)
        self.assertNotIn(stop.DENIAL, disputed["stop"])

    def test_replay_observation_and_scope_required(self):
        from floati.cross_stop import disable_advice
        from floati.cross_journal import TeardownProgress
        self.assertEqual(0, self.turn("disable")[0])
        view = CrossJournal.for_root(self.root).inspect_disk()
        start = cross_optin._latest_start(view.records)
        absent = Observation(ReadOutcome.CONFIRMED_ABSENT)
        for name, rows, observation in (("unavailable", view.records, Observation(ReadOutcome.UNKNOWN)),
                                         ("missing stop", view.records[:-3], absent),
                                         ("missing receipt", view.records[:-2] + view.records[-1:], absent)):
            with self.subTest(name):
                advice = disable_advice(self.root, replace(view, records=rows), start,
                                        {"state": "complete", "steps": []}, TeardownProgress(), observation)
                self.assertNotIn(stop.DENIAL, advice["stop"])
        with patch.object(self.store, "prove_unbound", return_value=False):
            self.assertNotIn(stop.DENIAL, self.turn("status")[1]["stop"])

    def test_resize_and_fallback(self):
        held = self.held()
        command = shlex.join(held["retry"])
        model = tui.model_from_root(self.root)
        for width, height, expected in ((160, 48, command), (40, 10, stop.PLAIN), (40, 9, COMPACT),
                                        (40, 8, COMPACT), (40, 7, SHORT), (36, 7, None), (40, 6, None),
                                        (40, 24, stop.PLAIN), (160, 48, command)):
            with self.subTest(width=width, height=height):
                frame = tui_render.render_frame(model, width, height, selected=0, color=False, hints="hint")
                lines = frame.splitlines()
                self.assertLessEqual(len(lines), height)
                self.assertTrue(all(len(line) <= width for line in lines))
                self.assertEqual("hint", lines[-1])
                text = " ".join(frame.replace("│", " ").split())
                if expected:
                    self.assertIn(expected, text)
                else:
                    self.assertNotIn("Run board", text)
                    self.assertNotIn("Floati could", text)
                if width < 160:
                    self.assertNotIn("floati cross disable", text)
                    self.assertNotIn(stop.PENDING, text)
        self.assertIn(command, tui_render.render_plain_dump(model).splitlines())

    def test_arrival_before_first_registration_and_descendant_wake(self):
        self.held()
        parked = self.case.directory / "late"
        self.cross.rename(parked)
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        frames, watches, scans = [], [], []
        native = tui.BoardFilesystemWakeup
        walk = os.walk

        def discover(*args, **kwargs):
            for item in walk(*args, **kwargs):
                scans.append(Path(item[0]))
                yield item

        def arrive():
            if parked.exists():
                parked.rename(self.cross)

        def subscribe(path):
            with patch.object(os, "walk", discover):
                if hasattr(select, "kqueue"):
                    arm = tui._KqueueBoardFilesystemWakeup._arm

                    def register(backend, fd):
                        arrive()
                        arm(backend, fd)

                    with patch.object(tui._KqueueBoardFilesystemWakeup, "_arm", register):
                        watches.append(native(path))
                else:
                    libc = ctypes.CDLL(None, use_errno=True)
                    add = libc.inotify_add_watch

                    def register(*args):
                        arrive()
                        return add(*args)

                    with patch.object(libc, "inotify_add_watch", register), patch.object(
                            tui.ctypes, "CDLL", return_value=libc):
                        watches.append(native(path))
            return watches[-1]

        owner = self

        class Terminal(StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return reader

            def write(self, value):
                if "HARBOR BOARD" in value:
                    frames.append(value)
                    if len(frames) == 1:
                        owner.assertIn(stop.PENDING, value)
                        fd = watches[0].fileno()
                        owner.assertFalse(select.select([fd], [], [], 0)[0])
                        owner.assertEqual(0, owner.turn("disable")[0])
                        owner.assertTrue(select.select([fd], [], [], 0)[0], "completion inside cross did not wake")
                    else:
                        os.write(writer, b"q")
                return super().write(value)

        screen = Terminal()
        with patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}),\
                patch.object(tui.termios, "tcgetattr", return_value=[]), patch.object(tui.termios, "tcsetattr"),\
                patch.object(tui.tty, "setcbreak"), patch.object(tui.shutil, "get_terminal_size",
                                                              return_value=os.terminal_size((180, 48))),\
                patch.object(tui, "BoardFilesystemWakeup", side_effect=subscribe):
            self.assertEqual(0, tui.run_board(model_loader=lambda: tui.model_from_root(self.root), model_root=self.home,
                                              input_stream=screen, output_stream=screen, terminal_response=b"\x1b[?1;2c"))
        self.assertEqual(1, scans.count(self.home))
        self.assertIn("Cross-machine was turned off for this folder.", frames[1])
        self.assertNotIn("floati cross disable", frames[1])

    def test_native_replaced_descendant_during_registration(self):
        from tests.readiness import wait_readable

        parent = self.home / "subtree"
        parent.mkdir()
        child = parent / "nested"
        parked = self.case.directory / "old"
        bound = []

        def insert():
            if not child.exists():
                child.mkdir()

        def exchange():
            if not parked.exists():
                child.rename(parked)
                child.mkdir()
                (child / "latest").touch()

        if hasattr(select, "kqueue"):
            arm = tui._KqueueBoardFilesystemWakeup._arm

            def register(backend, fd):
                if os.path.samestat(os.fstat(fd), parent.stat()):
                    insert()
                arm(backend, fd)
                if child.exists() and os.path.samestat(os.fstat(fd), child.stat()):
                    bound.append(fd)
                    exchange()

            with patch.object(tui._KqueueBoardFilesystemWakeup, "_arm", register):
                watch = tui.BoardFilesystemWakeup(self.home)
        else:
            libc = ctypes.CDLL(None, use_errno=True)
            add = libc.inotify_add_watch

            def register(fd, name, mask):
                if os.fsdecode(name) == str(parent):
                    insert()
                wd = add(fd, name, mask)
                if os.fsdecode(name) == str(child):
                    bound.append(wd)
                    exchange()
                return wd

            with patch.object(libc, "inotify_add_watch", register), patch.object(tui.ctypes, "CDLL", return_value=libc):
                watch = tui.BoardFilesystemWakeup(self.home)
        self.addCleanup(watch.close)
        self.assertTrue(bound)
        self.assertLessEqual(len(bound), 2)
        wait_readable(watch.fileno(), "no parent event after directory swap")
        self.assertTrue(watch.drain())
        (child / "latest").write_bytes(b"new")
        wait_readable(watch.fileno(), "replacement subtree not covered")
        self.assertTrue(watch.drain())

    def test_resize_tracks_activity_and_hints(self):
        from tests.test_tui_render import TuiRenderTests

        self.held()
        base = TuiRenderTests().model()
        model = replace(base, cross_stop=tui.model_from_root(self.root).cross_stop)
        key = model.nodes[0]["node_id"]
        activity = {key: [0, 1, 2, 3, 4]}
        glyphs = tui_render.activity_braille(activity[key])
        for width, height in ((180, 55), (40, 9), (40, 7), (40, 6), (180, 55)):
            lines = tui_render.render_frame(model, width, height, selected=0, color=False,
                                             activity_by_node=activity, hints="actions").splitlines()
            self.assertEqual("actions", lines[-1])
            positions = tui_render.node_activity_positions(model, width, height, activity)
            rows = tui_render.node_row_positions(model, width, height)
            if width == 40:
                self.assertFalse(positions or rows)
            else:
                row, column = positions[key]
                self.assertEqual(row, rows[0])
                self.assertTrue(lines[row - 1][column - 1:].startswith(glyphs))

    def kqueue(self, register):
        queue = SimpleNamespace(control=lambda events, *_: register(events[0].args[0]) if events else [],
                                close=lambda: None)
        with binding.HostWatchBindingGapTests().kqueue_api(),\
                patch.object(select, "kqueue", create=True, return_value=queue):
            return tui._KqueueBoardFilesystemWakeup(self.home)

    def test_kqueue_arms_parents_and_rebinds_replacement(self):
        nested = self.home / "other"
        nested.mkdir()
        child = nested / "late"
        leaf = child / "ready"
        moved = self.case.directory / "old"

        def register(fd):
            if os.path.samestat(os.fstat(fd), nested.stat()) and not child.exists():
                child.mkdir()
                leaf.write_bytes(b"first")
            if leaf.exists() and os.path.samestat(os.fstat(fd), leaf.stat()) and not moved.exists():
                leaf.rename(moved)
                leaf.write_bytes(b"second")
            return []

        watch = self.kqueue(register)
        self.addCleanup(watch.close)
        self.assertTrue(child in watch._descriptors, "missing child")
        self.assertTrue(leaf in watch._descriptors, "missing leaf")
        self.assertTrue(os.path.samestat(os.fstat(watch._descriptors[leaf]), leaf.stat()))
        latest = self.case.directory / "different"
        latest.write_bytes(b"final")
        latest.replace(leaf)
        with binding.HostWatchBindingGapTests().kqueue_api():
            watch._refresh()
        self.assertTrue(os.path.samestat(os.fstat(watch._descriptors[leaf]), leaf.stat()))

    def test_kqueue_churn_is_bounded_and_closes_registration(self):
        target = self.home / "changing"
        target.write_bytes(b"first")
        fds, changes = [], []

        def register(fd):
            fds.append(fd)
            if os.path.samestat(os.fstat(fd), target.stat()):
                self.assertLess(len(changes), 3)
                changes.append(True)
                target.rename(self.case.directory / f"old-{len(changes)}")
                target.write_bytes(b"again")
            return []

        with self.assertRaises(ProtocolRefusal):
            watch = self.kqueue(register)
            watch.close()
        self.assertTrue(changes)
        for fd in fds:
            with self.assertRaises(OSError):
                os.fstat(fd)
