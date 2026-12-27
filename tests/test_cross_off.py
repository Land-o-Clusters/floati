"""After you turn it off, every reader says it is off, and no uncertain state is ever shown as off.

Every root runs the real `SecretServiceStore` over the repository's fixture helper.
"""
from __future__ import annotations

import errno
import io
import json
import os
import shlex
import shutil
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

from floati import cross_address, cross_installed, cross_keystore, cross_optin, cross_pair_material
from floati.cli import main
from floati.cross_journal import CrossJournal
from floati.cross_keystore import Observation, ReadOutcome, WriteOutcome
from floati.cross_stop import board_stop
from floati.cross_unit import uninstall_refusal
from floati.errors import ProtocolRefusal
from tests.test_cross_unfinished import UnfinishedCase

OFF = "Cross-machine is off for this folder."
NONE = "This folder has no record of cross-machine use."
UNFINISHED = "Turning on cross-machine use never finished for this folder."
BOARD = "The board does not read the key store. To see whether cross-machine is on, run"
PLAIN = (
    "Floati checked that its connections, its background service and its keys for this folder are gone.",
    "Your pairing history stays in this folder. One marker stays in your key store. It is not a key.",
    "It shows this folder used cross-machine, so a restored copy cannot pass as new. Remove it only if you will never "
    "turn cross-machine on again in this folder.")
NOT_TOLD = "Other machines were not told. If one of them still lists this machine, unpair it there too."
WAS_OFF = ("Cross-machine was turned off for this folder.", "To check that it is still off, run")


class OffCase(UnfinishedCase):
    def pair(self, fleet, label="peer"):
        return fleet.case.paired(fleet.root, fleet.store, label)[0]

    def used(self, *, pair=True):
        """Turned on, paired and turned off."""
        fleet = self.fleet()
        self.on(fleet)
        fleet.pair_id = self.pair(fleet) if pair else None
        self.off(fleet)
        return fleet

    def cut(self, fleet, method="_publish_enable_inventory"):
        """An enable that stopped: with its right in the store, or before it."""
        with patch.object(CrossJournal, method, side_effect=OSError(errno.ENOSPC, "injected")):
            self.assertEqual(35, fleet.turn("enable")[0])

    def send(self, fleet):
        """What a peer send meets when it asks whether cross-machine is on."""
        with fleet.case.backend(fleet.root, fleet.store):
            try:
                cross_address._open_admitted(fleet.root, cross_optin.open_peer, sender="local", registry=Mock())
            except ProtocolRefusal as refusal:
                return refusal.code, refusal.detail, refusal.remedy
        return None, None, None

    def said(self, fleet):
        """Every sentence of every reader, by reader."""
        code, status = fleet.turn("status")
        with patch.object(cross_optin, "repair_store", return_value={}):
            repaired, repair = fleet.turn("status", "--repair")
        return {"status": (code, status), "repair": (repaired, repair), "send": self.send(fleet), "board": board_stop(fleet.root)}

    def text(self, value):
        return json.dumps(value, ensure_ascii=False, default=str)


class OffTests(OffCase):
    def test_a_folder_that_was_turned_off_says_so_everywhere(self):
        def again(fleet):
            self.on(fleet)
            fleet.pair_id = self.pair(fleet, "second")
            self.off(fleet)
            return fleet

        def unpaired(fleet):
            self.on(fleet)
            pair = self.pair(fleet)
            self.assertEqual(0, fleet.turn("unpair", "--pair-id", pair)[0])
            self.off(fleet)
            return fleet

        for name, make, ended in (("never paired", lambda: self.used(pair=False), 0), ("paired", self.used, 1),
                                  ("a second time", lambda: again(self.used()), 1),
                                  ("unpaired first", lambda: unpaired(self.fleet()), 0)):
            with self.subTest(name):
                fleet = make()
                (fleet.cross / "staging").mkdir(mode=0o700)  # Every real pairing leaves this folder behind.
                before = fleet.image()
                said = self.said(fleet)
                for reader in ("status", "repair"):
                    code, evidence = said[reader]
                    self.assertEqual((0, OFF, "published", False),
                                     (code, evidence["copy"], evidence["journal"], evidence["pending"]), evidence)
                    self.assertIn(f"Cross-machine stop for {shlex.quote(str(fleet.root.tenant_home))}. Time unknown.", evidence["stop_detail"])
                    self.assertEqual([*PLAIN, *([NOT_TOLD] if ended else [])], evidence["stop"])
                    self.assertNotIn("could not", self.text(evidence))
                    self.assertEqual(ended, len(evidence["pairs_ended"]))
                    self.assertTrue(all(row["state"] == "revoked" for row in evidence["pairs"]))
                if ended:
                    row, = said["status"][1]["pairs_ended"]
                    self.assertEqual(fleet.pair_id, row["pair_id"])
                    self.assertIn(f"floati cross unpair --root ROOT --pair-id {fleet.pair_id}", row["copy"])
                self.assertEqual((
                    "cross_disabled", "Cross-machine is off for this Floati folder. Nothing was sent.",
                    shlex.join(["floati", "cross", "enable", "--root", str(fleet.root.tenant_home)]),
                ), said["send"])
                self.assertEqual((*WAS_OFF, shlex.join(["floati", "cross", "status", "--root", str(fleet.root.tenant_home)])),
                                 said["board"])
                self.assertNotIn(OFF, said["board"])
                self.assertEqual(before, fleet.image(), "a read wrote")
                code, evidence = fleet.turn("disable")
                self.assertEqual((0, "complete", OFF), (code, evidence["state"], evidence["copy"]))
                self.assertNotIn("could not", " ".join(evidence["stop"]))
                self.assertIsNone(uninstall_refusal(fleet.case.install, ()))

    def test_unpair_after_a_stop_says_that_the_pairs_ended_with_it(self):
        fleet = self.used()
        before = fleet.image()
        for pair, state in ((fleet.pair_id, ("revoked", "already")), ("ab" * 16, ("absent", "covered"))):
            with self.subTest(state=state):
                code, evidence = fleet.turn("unpair", "--pair-id", pair)
                self.assertEqual((0, f"{OFF} Its pairs ended with it.", *state, False),
                                 (code, evidence["copy"], evidence["state"], evidence["reason"], evidence["active_here"]))
        self.assertEqual(before, fleet.image(), "nothing was left to unpair")

    def test_unpair_without_the_proof_does_not_say_off(self):
        fleet = self.used()
        with patch.object(CrossJournal, "read_off", return_value=None):
            code, evidence = fleet.turn("unpair", "--pair-id", fleet.pair_id)
        self.assertNotEqual(0, code)
        self.assertNotIn(OFF, self.text(evidence))

    def test_repair_on_a_stopped_folder_never_takes_a_newer_pair_for_a_dead_one(self):
        """Another process turns it on and pairs between the first read and the clean-up."""
        fleet = self.used()
        (fleet.cross / "staging").mkdir(mode=0o700)
        recover, made = cross_pair_material.recover_dead_pairings, []

        def late(*args, **kwargs):
            self.assertIsNotNone(kwargs["locked_records"])
            self.on(fleet)
            made.append(self.pair(fleet, "new"))
            return recover(*args, **kwargs)

        with patch.object(cross_optin, "repair_store", return_value={}),\
                patch.object(cross_pair_material, "recover_dead_pairings", late):
            code, evidence = fleet.turn("status", "--repair")
        self.assertEqual((35, "unknown"), (code, evidence["repair"]["staging"]))
        self.assertIn(f"pair/{made[0]}", fleet.store.kept_slots())
        self.assertTrue((fleet.cross / "pairs" / made[0]).is_dir())

    def test_no_uncertain_state_is_shown_as_off(self):
        def marker_gone(fleet):
            (fleet.items.path / "item-provenance").unlink()

        def key_left(fleet):
            self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("pair/" + "a" * 32, None, b"left behind"))

        def open_intent(fleet):
            with patch.object(fleet.store, "_issue", return_value=cross_keystore._KILLED):
                self.assertIs(WriteOutcome.UNKNOWN, fleet.store.replace("sentinel", None, b"value"))

        def foreign_entry(fleet):
            self.assertTrue(fleet.store.intent_directory.ensure())
            (fleet.store.intents / "notes.txt").write_bytes(b"")

        def on_again_with_the_old_folder(fleet):
            image = fleet.image()
            self.on(fleet)
            fleet.put(image, folder_only=True)

        def folder_from_when_it_was_on(fleet):
            self.on(fleet)
            image = fleet.image()
            self.off(fleet)
            fleet.put(image, folder_only=True)

        def folder_lost(fleet):
            shutil.rmtree(fleet.cross)

        def torn_tail(fleet):
            journal, = fleet.cross.glob("journal-g*.jsonl")
            with open(journal, "ab") as handle:
                handle.write(b'{"cause":')

        def unreadable(outcome, slot):
            def change(fleet):
                observe = fleet.store.observe
                patcher = patch.object(fleet.store, "observe",
                                       lambda name: Observation(outcome) if name == slot else observe(name))
                patcher.start()
                self.addCleanup(patcher.stop)
            return change

        def stop_open(fleet):
            self.on(fleet)
            with patch.object(cross_installed.InstalledInventory, "checks", return_value={}):
                self.assertEqual(35, fleet.turn("disable")[0])

        cases = {change.__name__: change for change in (
            marker_gone, key_left, open_intent, foreign_entry, on_again_with_the_old_folder, folder_from_when_it_was_on,
            folder_lost, torn_tail, stop_open, self.cut)}
        cases["cut before the right"] = lambda fleet: self.cut(fleet, "_install_enable_create")
        for slot in ("anchor", "sentinel", "quota-migration"):
            for outcome in (ReadOutcome.LOCKED, ReadOutcome.UNKNOWN):
                cases[f"{slot} {outcome.value}"] = unreadable(outcome, slot)
        for name, change in cases.items():
            with self.subTest(name):
                fleet = self.used()
                change(fleet)
                for reader, value in self.said(fleet).items():
                    self.assertNotIn(OFF, self.text(value), reader)
                    self.assertNotIn(NONE, self.text(value), reader)
                    self.assertNotIn("is off for this Floati folder", self.text(value), reader)
                code, evidence = fleet.turn("status")
                self.assertEqual((35, True), (code, evidence["pending"]), evidence)
                self.assertNotIn("pairs_ended", evidence)

    def test_disable_again_without_the_proof_does_not_say_off(self):
        """It has nothing left to stop, but the marker is gone or a key is still there."""
        for name in ("marker", "key"):
            with self.subTest(name):
                fleet = self.used()
                if name == "marker":
                    (fleet.items.path / "item-provenance").unlink()
                else:
                    self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("pair/" + "a" * 32, None, b"left behind"))
                code, evidence = fleet.turn("disable")
                self.assertEqual((0, "complete"), (code, evidence["state"]))
                self.assertNotIn(OFF, self.text(evidence))

    def test_another_roots_folder_is_not_this_roots_answer(self):
        """The other root was used and turned off as well, so only the recorded path tells the two apart."""
        source, fleet = self.used(), self.used(pair=False)
        fleet.put((source.image()[0], None, None), folder_only=True)
        for reader, value in self.said(fleet).items():
            self.assertNotIn(OFF, self.text(value), reader)
        self.assertEqual(35, fleet.turn("status")[0])

    def test_an_older_copy_of_a_stopped_folder_is_off_with_its_own_facts(self):
        """R12 Am5.5 accepts this copy. The store is empty, so the sentence is true. The facts are that copy's."""
        fleet = self.used()
        first, image = fleet.pair_id, fleet.image()
        self.on(fleet)
        self.pair(fleet, "later")
        self.off(fleet)
        fleet.put(image, folder_only=True)
        code, evidence = fleet.turn("status")
        self.assertEqual((0, OFF, [first]), (code, evidence["copy"], [row["pair_id"] for row in evidence["pairs_ended"]]))
        self.assertEqual([*PLAIN, NOT_TOLD], evidence["stop"])
        self.assertEqual((*WAS_OFF, shlex.join(["floati", "cross", "status", "--root", str(fleet.root.tenant_home)])),
                         board_stop(fleet.root))

    def test_the_whole_text_after_a_stop(self):
        from floati.cross_stop import off_lines

        for pairs in (0, 2):
            with self.subTest(pairs=pairs):
                fleet = self.fleet()
                self.on(fleet)
                for number in range(pairs):
                    self.pair(fleet, f"peer{number}")
                expected = (OFF, [*PLAIN, *([NOT_TOLD] if pairs else [])], pairs)
                for verb in ("disable", "disable", "status"):
                    code, evidence = fleet.turn(verb)
                    self.assertEqual((0, *expected), (code, evidence["copy"], evidence["stop"], len(evidence["pairs_ended"])))
                    for detail in ("Time unknown", "Local record for enable", "anchor was absent", "no_listener passed"):
                        self.assertIn(detail, " ".join(evidence["stop_detail"]))
        receipt = dict(kind="cross_teardown_receipt", checks=dict(evidence_missing=True))
        self.assertEqual([*PLAIN[1:]], off_lines([receipt], []), "a check that is missing is not claimed")

    def test_the_marker_is_mentioned_only_while_it_is_there(self):
        fleet = self.used(pair=False)
        for verb in ("disable", "status"):
            with self.subTest(verb=verb):
                self.assertIn("One marker stays", " ".join(fleet.turn(verb)[1]["stop"]))
                with patch.object(type(fleet.store), "read", return_value="never_established"):  # The person removed it.
                    evidence = fleet.turn(verb)[1]
                # Without its marker the stop is no longer proved, so the older record of it speaks.
                self.assertNotIn("copy", evidence)
                said = " ".join(evidence["stop"])
                self.assertIn("The pairing history remains.", said)
                self.assertNotIn("marker", said)

    def test_the_board_after_a_stop_fits_a_small_screen(self):
        from floati import tui
        from floati.tui_render import render_frame

        fleet = self.used()
        command = shlex.join(["floati", "cross", "status", "--root", str(fleet.root.tenant_home)])
        from dataclasses import replace
        short = "floati cross status --root \x2ftmp/fleet"
        model = replace(tui.model_from_root(fleet.root), cross_stop=(*WAS_OFF, short))
        frame = render_frame(model, 80, 40, selected=0, color=False)
        self.assertIn(" ".join([*WAS_OFF, short]), " ".join(frame.replace("│", " ").split()))
        for width in (40, 80, 200):
            with self.subTest(width=width):
                frame = render_frame(tui.model_from_root(fleet.root), width, 40, selected=0, color=False)
                self.assertLessEqual(max(map(len, frame.splitlines())), width)
                text = " ".join(frame.replace("│", " ").split())
                shown = len(command) <= width - 2
                self.assertIn(" ".join([*WAS_OFF, command]) if shown else
                              f"{WAS_OFF[0]} For the full record, run the same board command with --no-animation.", text)

    def test_a_folder_that_never_used_it_says_that(self):
        for made in (False, True):
            with self.subTest(folder=made):
                fleet = self.fleet()
                if made:
                    fleet.cross.mkdir(mode=0o700)
                code, evidence = fleet.turn("status")
                self.assertEqual((0, NONE, "absent"), (code, evidence["copy"], evidence["journal"]))
                self.assertNotIn("stop", evidence)

    def test_a_folder_that_is_on_without_a_listener_says_so(self):
        fleet = self.fleet()
        self.on(fleet)
        code, evidence = fleet.turn("status")
        self.assertEqual((0, "published"), (code, evidence["journal"]))
        self.assertEqual("Cross-machine is on for this folder. This machine only calls out.", evidence["copy"])
        self.assertEqual((BOARD, shlex.join(["floati", "cross", "status", "--root", str(fleet.root.tenant_home)])), board_stop(fleet.root))

    def test_uninstall_does_not_take_an_older_folder_for_off(self):
        """The configuration goes before a stop completes. Beside it, a completed stop is an older copy's."""
        fleet = self.used()
        image = fleet.image()
        self.on(fleet)
        fleet.put(image, folder_only=True)
        refusal = uninstall_refusal(fleet.case.install, ())
        self.assertEqual("uninstall_cross_state_unknown", refusal.code)


class UnfinishedStatusTests(OffCase):
    def commands(self, fleet, evidence):
        lines = evidence["copy"].split("\n")
        self.assertEqual(UNFINISHED, lines[0])
        return [shlex.split(line)[1:] for line in lines if line.startswith("floati ")]

    def dispatch(self, fleet, argv):
        out = io.StringIO()
        with fleet.case.backend(fleet.root, fleet.store), patch.object(cross_optin, "confirm", return_value=True),\
                patch("floati.cross_installed.tcp_listeners_absent", return_value=True), redirect_stdout(out),\
                redirect_stderr(io.StringIO()):
            return main(argv), json.loads(out.getvalue())["evidence"]

    def test_an_unfinished_enable_says_so_and_its_commands_work(self):
        for generation in (1, 2):
            for method, verbs in (("_publish_enable_inventory", ["enable", "disable"]), ("_install_enable_create", ["disable"])):
                for choice in range(len(verbs)):
                    with self.subTest(generation=generation, cut=method, choice=verbs[choice]):
                        fleet = self.later(generation)
                        self.cut(fleet, method)
                        code, evidence = fleet.turn("status")
                        self.assertEqual((35, True), (code, evidence["pending"]))
                        offered = self.commands(fleet, evidence)
                        self.assertEqual(verbs, [argv[1] for argv in offered])
                        code, result = self.dispatch(fleet, offered[choice])
                        self.assertEqual((0, {"enable": "enabled", "disable": "complete"}[verbs[choice]]),
                                         (code, result["state"]), result)

    def test_looking_at_an_unfinished_enable_changes_nothing(self):
        for method in ("_publish_enable_inventory", "_install_enable_create"):
            with self.subTest(cut=method):
                fleet = self.later(2)
                self.cut(fleet, method)
                before = fleet.image()
                self.assertTrue(fleet.turn("status")[1]["copy"].startswith(UNFINISHED))
                self.assertEqual(before, fleet.image())

    def test_first_files_left_by_a_kill_are_an_unfinished_enable(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        fleet.put(next(image for label, image in images.values() if "after rename journal.commit.seal" in label))
        self.assertIsNone(fleet.start_visible())
        offered, = self.commands(fleet, fleet.turn("status")[1])
        self.assertEqual((0, "complete"), (lambda code, result: (code, result["state"]))(*self.dispatch(fleet, offered)))

    def test_a_restored_start_is_not_called_unfinished(self):
        """The store moved on, or rows follow the start beside an empty store: the folder may be an older copy."""
        fleet, image = self.unfinished(1)
        fleet.put(image, folder_only=True)
        self.assertNotIn("copy", fleet.turn("status")[1])
        fleet = self.fleet()
        taken, publish = [], CrossJournal._publish_enable_inventory

        def first_row(journal, capability, record):
            result = publish(journal, capability, record)
            taken.append(fleet.image()) if not taken else None
            return result

        with patch.object(CrossJournal, "_publish_enable_inventory", first_row):
            self.on(fleet)
        self.off(fleet)
        fleet.put(taken[0], folder_only=True)
        code, evidence = fleet.turn("status")
        self.assertEqual(35, code)
        self.assertNotIn("copy", evidence)


class OpenFolderTests(OffCase):
    def named(self, evidence, folder):
        self.assertEqual(f"Other users can open this folder: {folder}. Floati needs it to be private.", evidence.get("detail"), evidence)
        remedy = evidence["remedy"]
        command = f"chmod 700 {shlex.quote(str(folder))}"
        self.assertEqual(f"If you own it, run {command}, then try again.", remedy)
        return command

    def test_a_folder_that_others_can_open_is_named_and_the_command_fixes_it(self):
        for name in ("cross", "cross-keystore", "install"):
            for verb in ("enable", "disable"):
                with self.subTest(folder=name, verb=verb):
                    fleet = self.fleet()
                    folder = {"cross": fleet.cross, "cross-keystore": fleet.store.intents, "install": fleet.metadata}[name]
                    if verb == "disable":
                        self.on(fleet)
                    elif name == "cross":
                        folder.mkdir()
                    elif name == "cross-keystore":
                        self.assertTrue(fleet.store.intent_directory.ensure())
                    folder.chmod(0o775)
                    with patch.object(cross_optin, "_installed_destination", return_value=fleet.case.install):
                        code, evidence = fleet.turn(verb)
                    self.assertNotEqual(0, code)
                    command = self.named(evidence, folder)
                    self.assertEqual(0o775, folder.stat().st_mode & 0o777, "Floati changed the mode itself")
                    subprocess.run(["/bin/sh", "-c", command], check=True)
                    if verb == "enable" and fleet.turn("status")[1].get("copy", "").startswith(UNFINISHED):
                        self.off(fleet)
                    code, evidence = fleet.turn(verb)
                    self.assertEqual(0, code, evidence)

    def test_status_names_it_when_it_cannot_read_the_store(self):
        fleet = self.fleet()
        self.on(fleet)
        fleet.store.intents.chmod(0o750)
        code, evidence = fleet.turn("status")
        self.assertEqual(35, code)
        self.named(evidence, fleet.store.intents)
        self.assertNotIn(OFF, self.text(evidence))

    def test_a_path_with_spaces_and_quotes_stays_one_argument(self):
        folder = "\x2ftmp/Kim's $(fleet)/cross"
        root = Mock(tenant_home=Mock())
        root.tenant_home.__truediv__ = lambda _, name: Mock(
            lstat=lambda: os.stat_result((0o040775, 1, 1, 1, os.getuid(), 0, 0, 0, 0, 0)), __str__=lambda _: folder)
        with patch.object(cross_optin, "_installed_destination", side_effect=ProtocolRefusal("x", "x")):
            said = cross_optin._open_folder(root)
        command = said["remedy"].removeprefix("If you own it, run ").removesuffix(", then try again.")
        self.assertEqual(["chmod", "700", folder], shlex.split(command))

    def test_every_other_cause_keeps_its_own_words(self):
        fleet = self.fleet()
        self.on(fleet)
        with self.subTest("another refusal while a folder is open"):
            fleet.store.intents.chmod(0o775)
            code, evidence = fleet.turn("enable")
            self.assertEqual("cross_enable_approval_invalid", evidence["code"])
            self.assertNotIn("Other users", self.text(evidence))
            fleet.store.intents.chmod(0o700)
        with self.subTest("a private folder"):
            with patch.object(cross_installed.InstalledInventory, "inventory", side_effect=cross_installed._refusal()):
                code, evidence = fleet.turn("disable")
            self.assertEqual(35, code)
            self.assertNotIn("Other users", self.text(evidence))
        with self.subTest("a link in its place"):
            real = fleet.cross.rename(fleet.cross.parent / "moved")
            real.chmod(0o775)
            fleet.cross.symlink_to(real)
            self.assertEqual({}, cross_optin._open_folder(fleet.root))
        with self.subTest("another user's folder"):
            fleet.cross.unlink()
            real.rename(fleet.cross)
            with patch.object(cross_optin.os, "getuid", return_value=os.getuid() + 1):
                self.assertEqual({}, cross_optin._open_folder(fleet.root))

    def test_the_key_store_admission_names_it_only_for_a_disputed_folder(self):
        fleet = self.fleet()
        self.on(fleet)
        fleet.store.intents.chmod(0o775)
        for reason, named in (("provenance_disputed", True), ("noninteractive_unqualified", False)):
            with self.subTest(reason), patch.object(cross_optin, "open_backend", side_effect=cross_keystore._unavailable(reason)):
                code, evidence = fleet.case.run_cli(fleet.root, "status")
                self.assertEqual((20, "cross_key_store_unavailable"), (code, evidence["code"]))
                self.assertEqual(named, "Other users can open this folder" in self.text(evidence))
