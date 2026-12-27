"""An enable that never finished can always be discarded, and a restored older folder still refuses.

Every root here runs the real `SecretServiceStore` over the repository's fixture helper. A `FixtureStore` cannot
answer what these tests ask: what the store still knows after a complete disable.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import errno
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import signal
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

from floati import cross_installed, cross_keystore, cross_optin
from floati.cross_anchor import Anchor, EnableCreate, Narrowing
from floati.cross_attended import approved_completion, approved_start
from floati.cross_authority import Capability
from floati.cross_coordinates import semantic
from floati.cross_gate import GateImage, GateOwner
from floati.cross_journal import SEAL, SEAL_FORMAT, CrossJournal, Storage, _project, genesis_head, line_digest
from floati.cross_keystore import Observation, ReadOutcome, WriteOutcome, decode_store_value
from floati.errors import ProtocolRefusal
from floati.framing import encode_frame
from floati.root import FloatiRoot
from tests import test_cross_optin as optin
from tests.temp_roots import REAL_TEMP_ROOT

DISCARDED = "Turning on cross-machine use never finished, so Floati removed that attempt. You can turn it on again."


class Fleet:
    """One installed root, its install and its independent store, which can be put back to an earlier image."""

    def __init__(self, directory):
        self.case = optin.InstalledPairingTests()
        home = directory / "fleet"
        home.mkdir(mode=0o700)
        self.root = FloatiRoot.open_direct_home(home)
        self.cross = home / "cross"
        self.case.install = directory / "install"
        self.metadata = self.case.install / ".floati-install"
        self.metadata.mkdir(mode=0o700, parents=True)
        self.case.units = directory / "units"
        self.items = optin.FixtureBackend(directory)
        self.store = self.items.store(self.root)
        self.approvals = []

    def close(self):
        if self.store._reads is not None:
            self.store._reads.close()

    def turn(self, *args):
        def confirm(start):
            self.approvals.append(start)
            return True

        with self.case.backend(self.root, self.store), patch.object(cross_optin, "confirm", side_effect=confirm),\
                patch("floati.cross_installed.tcp_listeners_absent", return_value=True):
            return self.case.run_cli(self.root, *args)

    def records(self):
        return CrossJournal.for_root(self.root).inspect_disk().records

    def anchor(self):
        value = self.store.observe("anchor").value
        return None if value is None else decode_store_value(value)

    def start_visible(self):
        return CrossJournal.for_root(self.root).visible_start()

    @staticmethod
    def _tree(folder):
        return {str(path.relative_to(folder)): path.read_bytes() if path.is_file() else None
                for path in sorted(folder.rglob("*"))} if folder.is_dir() else None

    def image(self):
        return self._tree(self.cross), self._tree(self.metadata), self._tree(self.items.path)

    @staticmethod
    def _put(folder, tree):
        shutil.rmtree(folder, ignore_errors=True)
        if tree is None:
            return
        folder.mkdir(mode=0o700)
        for name, data in tree.items():
            if data is None:
                (folder / name).mkdir(mode=0o700)
            else:
                (folder / name).write_bytes(data)
                (folder / name).chmod(0o600)

    def put(self, image, *, folder_only=False):
        cross, metadata, items = image
        self._put(self.cross, cross)
        if not folder_only:
            # No image here is newer than the first trust write, so the adapter had no folder of its own yet.
            shutil.rmtree(self.root.tenant_home / "cross-keystore", ignore_errors=True)
            owner = self.root.tenant_home / "cross-keystore.owner"
            if owner.exists():
                owner.unlink()
            self._put(self.metadata, metadata)
            for path in self.items.path.iterdir():
                path.unlink()
            for name, data in items.items():
                (self.items.path / name).write_bytes(data)

    @contextmanager
    def cuts(self):
        """Every different image that a kill or a full disk can leave before the create right is written."""
        images, open_ = {}, [True]

        def keep(label):
            if open_[0]:
                image = self.image()
                labels = images.setdefault(repr(image), ("", image))[0]
                images[repr(image)] = (f"{labels}; {label}", image)  # Several steps can leave the same bytes.

        create, append = Storage.create, Storage.append
        replace, mark = self.store.replace, self.store.mark_established

        def short(storage, name, data, existed):
            path = storage.directory / name
            size = path.stat().st_size if existed else 0
            for count in sorted({0, 1, len(data) // 2}):
                with open(path, "ab") as handle:
                    handle.write(data[:count])
                path.chmod(0o600)
                keep(f"{name} with {count} new bytes")
                os.truncate(path, size)
            if not existed:
                path.unlink()

        def short_create(storage, name, data):
            if open_[0]:
                short(storage, name, data, False)
            return create(storage, name, data)

        def short_append(storage, name, data):
            if open_[0]:
                short(storage, name, data, (storage.directory / name).exists())
            return append(storage, name, data)

        def slot(name, expected, successor):
            keep(f"before the first trust write ({name})")
            open_[0] = False
            return replace(name, expected, successor)

        def marked(root):
            keep("before the marker")
            result = mark(root)
            keep("after the marker")
            return result

        with patch.object(Storage, "before", lambda storage, step, name: keep(f"before {step} {name}")),\
                patch.object(Storage, "boundary", lambda storage, step, name: keep(f"after {step} {name}")),\
                patch.object(Storage, "create", short_create), patch.object(Storage, "append", short_append),\
                patch.object(self.store, "replace", slot), patch.object(self.store, "mark_established", marked):
            yield images


class UnfinishedCase(unittest.TestCase):
    def fleet(self):
        temporary = TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        fleet = Fleet(Path(temporary.name).resolve())
        self.addCleanup(fleet.close)
        return fleet

    def on(self, fleet):
        code, evidence = fleet.turn("enable")
        self.assertEqual((0, "enabled"), (code, evidence.get("state")), evidence)
        return evidence

    def off(self, fleet, *, discarded=None):
        code, evidence = fleet.turn("disable")
        self.assertEqual((0, "complete"), (code, evidence.get("state")), evidence)
        if discarded is not None:
            self.assertEqual(discarded, evidence.get("stop") == [DISCARDED], evidence)
        self.assertIsNone(fleet.anchor())
        self.assertEqual([], fleet.store.kept_slots())
        return evidence

    def refused(self, fleet, *args):
        before = fleet.image()
        code, evidence = fleet.turn(*args)
        self.assertNotEqual(0, code, evidence)
        after = fleet.image()
        for tree in (before[0], after[0]):
            if tree is not None:
                tree.pop("journal.lock", None)
        self.assertEqual(before, after, "a refusal changed the root")
        return evidence

    def later(self, generation):
        """A root whose next enable has this generation."""
        fleet = self.fleet()
        for _ in range(generation - 1):
            self.on(fleet)
            self.off(fleet, discarded=False)
        return fleet

    def unfinished(self, generation=1):
        """The image with a sealed start and an empty store, and the finished life that followed it."""
        fleet = self.later(generation)
        with fleet.cuts() as images:
            self.on(fleet)
        label, image = list(images.values())[-1]
        self.assertIn("before the first trust write (anchor)", label)
        return fleet, image


    def explained(self, evidence, code):
        """A copied or lost folder gets the two sentences that say so, on either verb."""
        self.assertEqual(code, evidence["code"], evidence)
        self.assertEqual(cross_optin._MISMATCH, {key: evidence.get(key) for key in ("detail", "remedy")})


class DiscardTests(UnfinishedCase):
    def interrupted(self, generation):
        fleet = self.later(generation)
        history = [semantic(row) for row in fleet.records() if row["kind"] == "cross_optin"]
        with fleet.cuts() as images:
            self.on(fleet)
        kinds = {"none": 0, "start": 0, "earlier": 0}
        for label, image in images.values():
            with self.subTest(cut=label, generation=generation):
                fleet.put(image)
                start = fleet.start_visible()
                kind = "none" if start is None else (
                    "start" if start["enable_generation"] == generation else "earlier")
                kinds[kind] += 1
                if fleet.cross.is_dir():
                    evidence = self.off(fleet)
                    if kind == "start":
                        self.assertEqual([DISCARDED], evidence["stop"])
                self.on(fleet)
                rows = [semantic(row) for row in fleet.records() if row["kind"] == "cross_optin"]
                self.assertEqual(history, rows[:len(history)], "earlier history changed")
        print("generation", generation, "images", len(images), kinds, flush=True)
        self.assertGreater(kinds["start"], 5)
        self.assertGreater(kinds["none" if generation == 1 else "earlier"], 5)

    def test_every_cut_of_a_first_enable_can_be_turned_off_and_on_again(self):
        self.interrupted(1)

    def test_every_cut_of_a_later_enable_can_be_turned_off_and_on_again(self):
        self.interrupted(2)

    def test_a_first_enable_can_be_retried_without_disable_until_its_start_is_visible(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        for label, image in images.values():
            with self.subTest(cut=label):
                fleet.put(image)
                if fleet.start_visible() is None:
                    self.on(fleet)
                else:
                    self.refused(fleet, "enable")

    def test_the_lost_approval_is_never_reissued(self):
        for generation in (1, 2):
            with self.subTest(generation=generation):
                fleet, image = self.unfinished(generation)
                lost = fleet.approvals[-1]
                fleet.put(image)
                self.refused(fleet, "enable", "--resume")
                self.refused(fleet, "enable")
                self.off(fleet, discarded=True)
                self.refused(fleet, "enable", "--resume")
                asked = len(fleet.approvals)
                self.on(fleet)
                self.assertEqual(asked + 1, len(fleet.approvals))
                fresh = fleet.approvals[-1]
                self.assertEqual(lost["enable_generation"] + 1, fresh["enable_generation"])
                for field in ("enable_id", "token", "human_act"):
                    self.assertNotEqual(lost[field], fresh[field])
                self.assertNotIn(semantic(approved_completion(lost)), [semantic(row) for row in fleet.records()])

    def test_a_finished_enable_gets_the_ordinary_stop_and_not_the_discard(self):
        fleet = self.fleet()
        self.on(fleet)
        evidence = self.off(fleet, discarded=False)
        self.assertNotIn(DISCARDED, evidence["stop"])
        self.assertGreater(len(evidence["stop"]), 1)

    def test_a_kill_inside_the_discard_itself_can_be_finished(self):
        """Each durable step of the discard, up to the stop record, fails once. The next disable completes."""
        fleet, image = self.unfinished(2)
        steps, step = 0, 0
        while True:
            fleet.put(image)
            step, seen = step + 1, [0]

            def cut(storage, operation, name):
                seen[0] += 1
                if seen[0] == step:
                    raise OSError(errno.EIO, "injected")

            with patch.object(Storage, "before", cut):
                code, evidence = fleet.turn("disable")
            if seen[0] < step:
                self.assertEqual(0, code, evidence)
                break
            if step % 5 != 1:  # One in five steps, each on the real adapter.
                continue
            steps += 1
            with self.subTest(step=step):
                self.off(fleet)
                self.on(fleet)
        self.assertGreater(steps, 5)


class RestoredFolderTests(UnfinishedCase):
    def test_a_used_root_whose_folder_shows_no_start_refuses(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        self.off(fleet)
        self.assertTrue(fleet.store.prove_unbound(), "the store kept more than the marker")
        refused = 0
        for label, image in images.values():
            fleet.put(image, folder_only=True)
            if fleet.start_visible() is not None:
                continue
            with self.subTest(cut=label):
                refused += 1
                asked = len(fleet.approvals)
                for verb, code in (("enable", "cross_publication_pending"), ("disable", "cross_closeout_unproved")):
                    if verb == "enable" or fleet.cross.is_dir():  # With no folder, disable opens no key store.
                        self.explained(self.refused(fleet, verb), code)
                self.assertEqual(asked, len(fleet.approvals), "it asked for an approval that it could not use")
        self.assertGreater(refused, 10)

    def test_an_empty_first_journal_beside_the_marker_refuses_in_the_journal_too(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        start = fleet.approvals[-1]
        self.off(fleet)
        for wanted in (None, "after rename journal.commit.seal"):
            with self.subTest(folder=wanted):
                image = (None,) if wanted is None else next(im for label, im in images.values() if wanted in label)
                fleet.put((image[0], None, None), folder_only=True)
                with fleet.case.backend(fleet.root, fleet.store):
                    journal, _ = cross_optin._journal(fleet.root, fleet.store, fleet.case.installed(fleet.store, fleet.root),
                                                      approve=lambda *_: True)
                with self.assertRaises(Exception) as caught:
                    journal.create(start["enable_id"], attended=start)
                self.assertEqual("cross_publication_pending", caught.exception.code)
                self.assertIsNone(fleet.anchor())

    def test_inventory_beside_an_empty_store_is_a_restored_folder(self):
        """Condition 3: rows after the start exist only after the create right, so the right was removed later."""
        for generation in (1, 2):
            with self.subTest(generation=generation):
                fleet = self.later(generation)
                taken = []
                publish = CrossJournal._publish_enable_inventory

                def first_row(journal, capability, record):
                    result = publish(journal, capability, record)
                    taken.append(fleet.image()) if not taken else None
                    return result

                with patch.object(CrossJournal, "_publish_enable_inventory", first_row):
                    self.on(fleet)
                self.off(fleet)
                fleet.put(taken[0], folder_only=True)
                self.assertEqual("cross_inventory_item", fleet.records()[-1]["kind"])
                self.assertEqual("cross_trust_anchor_mismatch", self.refused(fleet, "disable")["code"])
                self.refused(fleet, "enable")
                self.refused(fleet, "enable", "--resume")

    def test_a_start_after_an_enable_that_was_never_stopped_refuses(self):
        """Condition 4. No writer makes this folder: a genuine next start on a folder whose stop never finished."""
        fleet = self.later(1)
        self.on(fleet)
        taken, rename = [], Storage.rename

        def stopped(storage, source, target):
            rename(storage, source, target)
            if target == SEAL and not taken:
                journal = CrossJournal.for_root(fleet.root)
                if journal._verified(journal._load()[0])[0][-1].get("phase") == "disable_started":
                    taken.append(fleet.image())

        with patch.object(Storage, "rename", stopped):
            self.off(fleet)
        fleet.put(taken[0], folder_only=True)
        first = fleet.approvals[-1]
        start = approved_start("5" * 32, 2, "6" * 32, first["plan"], schema_version=2)
        journal = CrossJournal.for_root(fleet.root)
        checkpoint, raw = journal._load()
        line = journal._candidate_frame(checkpoint, journal._verified(checkpoint)[0], start)
        journal.storage.append(checkpoint["journal_file"], line)
        journal._commit_checkpoint(dict(
            journal._carry_opening(checkpoint, raw), through_seq=checkpoint["through_seq"] + 1, previous=journal._previous(checkpoint, raw),
            head_sha256=line_digest(line), byte_length=checkpoint["byte_length"] + len(line)))
        self.assertEqual(start, fleet.start_visible())
        self.refused(fleet, "disable")

    def test_a_start_beside_a_store_that_moved_on_refuses(self):
        """The older folder comes back while the same enable is on: the store names a completed enable."""
        fleet, image = self.unfinished(1)
        self.assertIsInstance(fleet.anchor(), Anchor)
        self.assertGreater(fleet.anchor().trust[2], 1)
        fleet.put(image, folder_only=True)
        self.assertEqual("cross_trust_anchor_mismatch", self.refused(fleet, "disable")["code"])
        self.refused(fleet, "enable")

    def test_a_copied_folder_on_a_root_without_the_marker_refuses(self):
        source, image = self.unfinished(2)
        fleet = self.fleet()
        fleet.put((image[0], None, None), folder_only=True)
        # The same path is part of the approval, so this copy is judged as if it were the same folder.
        start = fleet.start_visible()
        self.assertEqual(2, start["enable_generation"])
        source.put(image)
        (source.items.path / "item-provenance").unlink()
        self.assertEqual("never_established", source.store.read(source.root))
        self.explained(self.refused(source, "disable"), "cross_trust_anchor_mismatch")
        self.refused(source, "enable")
        self.assertEqual("never_established", source.store.read(source.root))

    def test_a_copied_journal_with_no_start_in_it_refuses_with_its_reason(self):
        """Without the marker, only an empty first journal may be cleared. This one belongs to a later enable."""
        fleet = self.later(2)
        with fleet.cuts() as images:
            self.on(fleet)
        image = list(images.values())[0][1]
        fleet.put(image)
        (fleet.items.path / "item-provenance").unlink()
        journal = CrossJournal.for_root(fleet.root)
        checkpoint, _ = journal._load()
        name = checkpoint["journal_id"].rsplit("-g", 1)[0] + "-g2"
        (fleet.cross / "journal-g2.jsonl").write_bytes(b"")
        journal._commit_checkpoint(dict(
            {key: checkpoint[key] for key in ("format",)}, journal_file="journal-g2.jsonl", journal_id=name, generation=2,
            through_seq=0, byte_length=0, head_sha256=genesis_head(name), previous=None, repair_intent=None,
            compaction_intent=None))
        self.assertIsNone(fleet.start_visible())
        self.explained(self.refused(fleet, "disable"), "cross_closeout_unproved")

    def test_the_marker_removed_by_hand_ends_this_folder_for_good(self):
        """What `cross.disable.kept.why` says of the command that disable shows beside it."""
        fleet = self.fleet()
        self.on(fleet)
        kept = self.off(fleet)["kept"]
        self.assertIn("Remove it only if you will never turn cross-machine on again in this folder.", kept["why"])
        self.assertIn("provenance", kept["remove"][-1])
        (fleet.items.path / "item-provenance").unlink()  # The item which that command names.
        self.assertEqual("never_established", fleet.store.read(fleet.root))
        asked = len(fleet.approvals)
        for _ in range(2):
            self.explained(self.refused(fleet, "enable"), "cross_publication_pending")
            self.off(fleet)
        self.assertEqual(asked, len(fleet.approvals))
        self.assertEqual("never_established", fleet.store.read(fleet.root))

    def test_a_seal_that_names_neither_checkpoint_stops_the_discard(self):
        """The command refuses such a folder at its first look. The stop itself must refuse it as well."""
        for generation in (1, 2):
            for seal in ("another digest", "no seal"):
                with self.subTest(generation=generation, seal=seal):
                    fleet, image = self.unfinished(generation)
                    fleet.put(image)
                    start = fleet.start_visible()
                    if seal == "no seal":
                        (fleet.cross / SEAL).unlink()
                    else:
                        (fleet.cross / SEAL).write_bytes(encode_frame({"format": SEAL_FORMAT, "checkpoint_sha256": "7" * 64}))
                    before = fleet.image()
                    with fleet.case.backend(fleet.root, fleet.store):
                        effects = fleet.case.installed(fleet.store, fleet.root)
                        journal, _ = cross_optin._journal(fleet.root, fleet.store, effects, approve=lambda *_: False)
                    with self.assertRaises(ProtocolRefusal):
                        journal.teardown_disable(Capability("L", verb="disable"), start, effects=effects)
                    self.assertEqual(before, fleet.image())
                    self.assertIsNone(fleet.anchor())
                    self.refused(fleet, "disable")

    def test_an_unreadable_slot_is_never_empty(self):
        for generation in (1, 2):
            fleet, image = self.unfinished(generation)
            fleet.put(image)
            observe = fleet.store.observe
            for slot in ("anchor", "sentinel", "quota-migration"):
                for outcome in (ReadOutcome.LOCKED, ReadOutcome.UNREACHABLE, ReadOutcome.UNKNOWN, ReadOutcome.OUTSTANDING):
                    with self.subTest(generation=generation, slot=slot, outcome=outcome.value), patch.object(
                            fleet.store, "observe", lambda name: Observation(outcome) if name == slot else observe(name)):
                        self.refused(fleet, "disable")
            with self.subTest(generation=generation, slot="marker"), patch.object(fleet.store, "read", return_value=None):
                self.refused(fleet, "disable")
            self.off(fleet, discarded=True)

    def test_an_unreadable_store_decides_nothing_about_first_files(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        fleet.put(next(image for label, image in images.values() if "after rename journal.commit.seal" in label))
        observe = fleet.store.observe
        with patch.object(fleet.store, "observe", lambda name: Observation(ReadOutcome.LOCKED) if name == "sentinel" else observe(name)):
            self.refused(fleet, "disable")
            self.refused(fleet, "enable")
        with patch.object(fleet.store, "read", return_value=None):
            self.refused(fleet, "disable")
            self.refused(fleet, "enable")
        self.off(fleet, discarded=True)

    def test_a_folder_copied_during_an_unfinished_enable_gains_nothing(self):
        """The accepted cost. The other end of the old pair still holds its own half."""
        fleet = self.later(2)
        with fleet.cuts() as images:
            self.on(fleet)
        image = list(images.values())[-1][1]
        old = fleet.approvals[-1]
        pair, owner = fleet.case.paired(fleet.root, fleet.store, "peer")
        journal = fleet.case.journal(fleet.root, fleet.store)
        peer = journal.lookup_pair(pair)["activation"]
        self.off(fleet)
        fleet.put(image, folder_only=True)
        self.off(fleet, discarded=True)
        asked = len(fleet.approvals)
        self.on(fleet)
        fresh = fleet.approvals[-1]
        self.assertEqual(asked + 1, len(fleet.approvals))
        self.assertFalse({old["enable_id"], old["token"]} & {fresh["enable_id"], fresh["token"]})
        self.assertNotIn(semantic(approved_completion(old)), [semantic(row) for row in fleet.records()])
        # What the other machine still presents: its pair, its enable identity and its gate owner.
        journal = fleet.case.journal(fleet.root, fleet.store)
        self.assertEqual({}, dict(_project(journal.read_committed(require_settled=True).records).active_pairs))
        self.assertNotEqual("published", journal.lookup_pair(pair)["state"])
        self.assertIs(ReadOutcome.CONFIRMED_ABSENT, fleet.store.observe(f"pair/{pair}").outcome)
        image = GateImage.decode((fleet.cross / "gate-state").read_bytes())
        self.assertEqual(frozenset(), image.pair_ids())
        for side in ("S-to-T", "T-to-S"):
            with self.assertRaises(Exception):
                image.counters(owner, side)
        handle = object()
        incoming = CrossJournal.for_root(
            fleet.root, provenance=fleet.store, anchor_store=fleet.store.anchor, quota_store=fleet.store.quota,
            enable_inventory=journal._enable_inventory, enable_approval=lambda *_: False,
            prove_pair_material=lambda record, *, phase: True, authenticate_open=lambda proof, live: live is handle)
        with self.assertRaises(Exception):
            incoming.open_authenticated(dict(
                schema_version=1, kind="remote_session_opened", id="session-old", pair_id=pair, direction="T-to-S",
                stream_id="ab" * 16, enable_id=old["enable_id"], enable_generation=old["enable_generation"],
                local_side="listener", peer_der_sha256=peer["peer_sha256"], gate_counter=1, owner_id="old"), handle)


class TrustOrderTests(UnfinishedCase):
    def watched(self, fleet, act):
        """Each independent write in order, with what the sealed folder and the store said just before it."""
        seen = []
        replace, mark = fleet.store.replace, fleet.store.mark_established

        def sealed():
            # The act under test holds the journal lock, so read the files it has sealed so far.
            journal = CrossJournal.for_root(fleet.root)
            checkpoint, raw = journal._load()
            self.assertEqual(sha256(raw).hexdigest(), journal._seal(), "an independent write met an unsealed journal")
            return [row.get("phase") or row["kind"] for row in journal._verified(checkpoint)[0]]

        def slot(name, expected, successor):
            value = decode_store_value(successor) if name == "anchor" and successor is not None else successor
            seen.append((name, value, fleet.store.read(fleet.root), sealed()))
            return replace(name, expected, successor)

        def marked(root):
            if fleet.store.read(root) != "established":
                seen.append(("marker", None, "never_established", sealed()))
            return mark(root)

        with patch.object(fleet.store, "replace", slot), patch.object(fleet.store, "mark_established", marked):
            act()
        return seen

    def test_the_marker_follows_the_sealed_start_and_precedes_every_trust_slot(self):
        fleet = self.fleet()
        seen = self.watched(fleet, lambda: self.on(fleet))
        self.assertEqual(("marker", None, "never_established", ["enable_started"]), seen[0])
        self.assertEqual("anchor", seen[1][0])
        self.assertIsInstance(seen[1][1], EnableCreate)
        self.assertEqual({"established"}, {marker for _, _, marker, _ in seen[1:]})

    def test_the_quota_slot_is_never_written_without_the_marker(self):
        """The legacy rollover fills a slot of its own, on a root that a first enable never marked."""
        from tests.test_cross_journal import _closeout, _seed_pairs

        fleet = self.fleet()
        with patch.object(CrossJournal, "_fixture_mode", True):  # Only to seed the historical folder.
            _seed_pairs(fleet.cross, utc_day=lambda: "2026-11-24")
            _closeout(CrossJournal(fleet.cross))
        self.assertEqual("never_established", fleet.store.read(fleet.root))
        journal = CrossJournal.for_root(
            fleet.root, provenance=fleet.store, anchor_store=fleet.store.anchor, quota_store=fleet.store.quota,
            utc_day=lambda: "2026-11-28", legacy_exclusion=lambda: nullcontext([]), enable_approval=lambda *_: False,
            quota_inventory=lambda: ())
        seen = self.watched(fleet, lambda: journal.seal_legacy_quota_cutoff(Capability("A", verb="legacy_rollover")))
        self.assertEqual(["marker", "quota-migration"], [name for name, *_ in seen][:2])
        self.assertEqual({"established"}, {marker for _, _, marker, _ in seen[1:]})

    def test_a_discard_without_the_marker_writes_it_before_the_stop_is_sealed(self):
        fleet = self.fleet()
        with fleet.cuts() as images:
            self.on(fleet)
        fleet.put(next(image for label, image in images.values() if "before the marker" in label))
        self.assertEqual("never_established", fleet.store.read(fleet.root))
        seen = self.watched(fleet, lambda: self.off(fleet, discarded=True))
        self.assertEqual(("marker", None, "never_established", ["enable_started"]), seen[0])
        self.assertIsInstance(seen[1][1], Narrowing)
        self.assertEqual({"established"}, {marker for _, _, marker, _ in seen[1:]})

    def test_the_stop_is_sealed_before_the_store_is_emptied(self):
        """An empty store always meets a sealed stop, for a bare start and for one that holds its create right."""
        for state in ("bare", "create right"):
            with self.subTest(state=state):
                fleet, image = self.unfinished(1)
                if state == "bare":
                    fleet.put(image)
                else:
                    fleet = self.fleet()
                    with patch.object(CrossJournal, "_publish_enable_inventory", side_effect=OSError(errno.ENOSPC, "full")):
                        self.assertEqual(35, fleet.turn("enable")[0])
                    self.assertIsInstance(fleet.anchor(), EnableCreate)
                seen = self.watched(fleet, lambda: self.off(fleet, discarded=True))
                self.assertNotIn(EnableCreate, [type(value) for _, value, _, _ in seen])
                self.refused(fleet, "enable", "--resume")
                emptied = [phases for name, value, _, phases in seen if name == "anchor" and value is None]
                self.assertEqual(1, len(emptied))
                self.assertIn("disable_started", emptied[0])


class AttributionTests(UnfinishedCase):
    ITEMS = {"configuration": "cross-endpoint.json", "ballast": "closeout.ballast", "gate-owner": "gate-owner",
             "gate-state": "gate-state"}

    def short(self, name, count, foreign=None, fleet=None):
        """An enable whose write of one item stopped after `count` bytes."""
        fleet = fleet or self.fleet()
        wanted = self.ITEMS[name]
        create, plain = cross_installed._create, Storage.create

        def cut(folder, data):
            (folder / wanted).write_bytes((data if foreign is None else foreign)[:count if foreign is None else None])
            (folder / wanted).chmod(0o600)
            raise OSError(errno.ENOSPC, "injected full disk")

        def installed(fd, target, data):
            return cut(fleet.metadata if name == "configuration" else fleet.cross, data) if target == wanted else (
                create(fd, target, data))

        def stored(storage, target, data):
            return cut(fleet.cross, data) if target == wanted else plain(storage, target, data)

        with patch.object(cross_installed, "_create", installed), patch.object(Storage, "create", stored):
            code, evidence = fleet.turn("enable")
        self.assertEqual(35, code, evidence)
        self.assertIsInstance(fleet.anchor(), EnableCreate)
        return fleet, (fleet.metadata if name == "configuration" else fleet.cross) / wanted

    def test_a_short_item_file_goes_with_its_attempt(self):
        for name in self.ITEMS:
            for count in (0, 1, 60):
                with self.subTest(item=name, bytes=count):
                    fleet, path = self.short(name, count)
                    self.off(fleet, discarded=True)
                    self.assertFalse(path.exists())
                    self.assertFalse((fleet.metadata / "cross-endpoint.json").exists())
                    self.on(fleet)

    def test_a_short_gate_file_after_an_earlier_pairing_goes_too(self):
        """An earlier enable left the pairing folder behind. The half-written gate of this one is not read for pairs."""
        for name in ("gate-owner", "gate-state"):
            for count in (0, 1, 60):
                with self.subTest(item=name, bytes=count):
                    fleet = self.fleet()
                    self.on(fleet)
                    (fleet.cross / "staging").mkdir(mode=0o700)
                    self.off(fleet)
                    fleet, path = self.short(name, count, fleet=fleet)
                    self.off(fleet, discarded=True)
                    self.assertFalse(path.exists())
                    self.on(fleet)

    def test_a_file_that_floati_did_not_write_stays_and_is_named(self):
        for name in self.ITEMS:
            with self.subTest(item=name):
                fleet, path = self.short(name, None, foreign=b"someone else's bytes\n")
                before = path.stat().st_ino
                for _ in range(2):
                    code, evidence = fleet.turn("disable")
                    self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
                    named = " ".join(evidence["remove_by_hand"])
                    self.assertIn(str(path), named)
                    self.assertEqual(1, len(evidence["remove_by_hand"]), named)
                    self.assertEqual((b"someone else's bytes\n", before), (path.read_bytes(), path.stat().st_ino))
                path.rename(path.parent.parent / "moved")
                self.off(fleet, discarded=True)
                self.on(fleet)

    def test_a_short_file_without_a_sealed_intent_stays(self):
        """The same first bytes at the known place, but this start never sealed that it would write them."""
        fleet, image = self.unfinished(1)
        config = (fleet.metadata / "cross-endpoint.json").read_bytes()
        fleet.put(image)
        path = fleet.metadata / "cross-endpoint.json"
        path.write_bytes(config[:20])
        path.chmod(0o600)
        code, evidence = fleet.turn("disable")
        self.assertEqual(35, code, evidence)
        self.assertIn(str(path), " ".join(evidence["remove_by_hand"]))
        self.assertEqual(config[:20], path.read_bytes())

    def test_a_gate_that_still_names_a_pair_nobody_revoked_stays(self):
        """Its entries are the only trace of that pair here, so the stop may not take the image with it."""
        fleet = self.fleet()
        self.on(fleet)
        start = semantic(next(row for row in fleet.records() if row.get("phase") == "enable_started"))
        path = fleet.cross / "gate-state"
        image = GateImage.decode(path.read_bytes())
        owner = GateOwner(image.journal_id, start["enable_id"], start["enable_generation"], "c" * 32, "a" * 32)
        path.write_bytes(image.provision(owner).encoded())
        before = path.read_bytes()
        for _ in range(2):
            code, evidence = fleet.turn("disable")
            self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
            self.assertIn(str(path), " ".join(evidence["remove_by_hand"]))
            self.assertEqual(before, path.read_bytes())

    def test_a_link_at_a_known_place_is_not_followed_or_removed(self):
        fleet, path = self.short("configuration", 0)
        target = path.parent / "target"
        target.write_bytes(b"")
        path.unlink()
        path.symlink_to(target)
        code, evidence = fleet.turn("disable")
        self.assertEqual(35, code, evidence)
        self.assertIn(str(path), " ".join(evidence["remove_by_hand"]))
        self.assertTrue(path.is_symlink() and target.exists())


class RecordedActivationTests(UnfinishedCase):
    def recorded(self, sealed):
        """A pair whose activation is in the journal while the anchor is still one step behind."""
        fleet = self.fleet()
        self.on(fleet)
        rename, replace = Storage.rename, fleet.store.replace

        def seal(storage, source, target):
            if target == SEAL and not sealed:
                journal = CrossJournal.for_root(fleet.root)
                if journal._verified(journal._load()[0])[0][-1]["kind"] == "cross_pair_active":
                    raise OSError(errno.EIO, "injected")
            rename(storage, source, target)

        def slot(name, expected, successor):
            journal = CrossJournal.for_root(fleet.root)
            if name == "anchor" and journal._verified(journal._load()[0])[0][-1]["kind"] == "cross_pair_active":
                raise OSError(errno.EIO, "injected")
            return replace(name, expected, successor)

        with patch.object(Storage, "rename", seal), patch.object(fleet.store, "replace", slot), self.assertRaises(Exception):
            fleet.case.paired(fleet.root, fleet.store, "peer")
        journal = CrossJournal.for_root(fleet.root)
        active = journal._verified(journal._load()[0])[0][-1]
        self.assertEqual("cross_pair_active", active["kind"])
        return fleet, active["pair_id"]

    def test_disable_ends_a_pair_whose_activation_never_settled(self):
        for sealed in (True, False):
            with self.subTest(sealed=sealed):
                fleet, pair = self.recorded(sealed)
                written, replace = [], fleet.store.replace

                def slot(name, expected, successor):
                    written.append(decode_store_value(successor) if name == "anchor" and successor is not None else None)
                    return replace(name, expected, successor)

                with patch.object(fleet.store, "replace", slot):
                    evidence = self.off(fleet, discarded=False)
                self.assertEqual([pair], [row["pair_id"] for row in evidence["pairs_ended"]])
                # No write ever makes the pair usable: the first one already names the stop.
                self.assertIsInstance(written[0], Narrowing)
                self.assertEqual("disable_started", written[0].body()["phase"])
                self.assertEqual({}, dict(_project(fleet.records()).active_pairs))
                self.on(fleet)

    def test_an_activation_that_the_store_does_not_lag_by_one_step_is_not_stopped_this_way(self):
        fleet, _ = self.recorded(True)
        self.assertEqual(0, fleet.turn("disable")[0])
        older = self.fleet()
        self.on(older)
        first, _ = older.case.paired(older.root, older.store, "one")
        copy = older.image()
        older.case.paired(older.root, older.store, "two")
        older.put(copy, folder_only=True)
        self.assertEqual("cross_trust_anchor_mismatch", self.refused(older, "disable")["code"])


class AbandonedGateTests(UnfinishedCase):
    def test_an_abandoned_gate_replacement_stops_nothing(self):
        """A writer died between its temporary file and the rename. The published gate stays the only evidence."""
        for left in (b"", b"{", b"not a gate image"):
            for act in ("unpair", "disable"):
                with self.subTest(left=left, act=act):
                    fleet = self.fleet()
                    self.on(fleet)
                    pair, _ = fleet.case.paired(fleet.root, fleet.store, "peer")
                    temporary = fleet.cross / ".gate-state.tmp"
                    temporary.write_bytes(left)
                    temporary.chmod(0o600)
                    if act == "unpair":
                        code, evidence = fleet.turn("unpair", "--pair-id", pair)
                        self.assertEqual(0, code, evidence)
                        self.assertFalse(temporary.exists())
                        self.assertEqual(frozenset(), GateImage.decode((fleet.cross / "gate-state").read_bytes()).pair_ids())
                    self.off(fleet)
                    self.assertFalse(temporary.exists())
                    self.on(fleet)


class StagingTests(UnfinishedCase):
    """The adapter's temporary files are never evidence, and a live writer never loses one (R8.2, 2026-12-23)."""

    STEPS = {"intent staging created, not yet locked": ("open", ".staging"),
             "intent staging written, not yet linked": ("link", ".staging"),
             "intent linked, staging not yet unlinked": ("unlink", ".staging"),
             "fence staging written, not yet renamed": ("replace", ".fence-staging")}

    def paired(self):
        fleet = self.fleet()
        self.on(fleet)
        return fleet, fleet.case.paired(fleet.root, fleet.store, "peer")[0]

    @contextmanager
    def writer(self, fleet, pair, act, step):
        """Another process that writes to the store and stops at `step`. Yields its process ID and its staging file."""
        call, suffix = self.STEPS[step]
        reached, real = fleet.root.tenant_home.parent / f"reached-{act}", getattr(os, call)
        reached.unlink() if reached.exists() else None
        pid = os.fork()
        if pid == 0:
            code = 9
            try:
                signal.signal(signal.SIGUSR1, lambda *_: None)

                def stop(first, *args, **kwargs):
                    result = real(first, *args, **kwargs) if call == "open" else None
                    if re.fullmatch(r"\.[0-9a-f]{32}" + re.escape(suffix), Path(str(first)).name) and not reached.exists():
                        reached.with_suffix(".new").write_text(str(first))
                        os.rename(reached.with_suffix(".new"), reached)
                        signal.pause()
                    return result if call == "open" else real(first, *args, **kwargs)

                fleet.store = fleet.items.store(fleet.root)
                with patch.object(cross_keystore.os, call, stop):
                    if act == "key":
                        value = b"independent pair item"
                        code = 0 if fleet.store.replace(f"pair/{pair}", value, value + b" 2") is WriteOutcome.APPLIED else 1
                    else:
                        code = fleet.turn("unpair", "--pair-id", pair)[0]
                fleet.close()
            finally:
                os._exit(code)
        try:
            until = time.monotonic() + 20
            while not reached.exists() and time.monotonic() < until:
                time.sleep(0.01)
            self.assertTrue(reached.exists(), "the writer never reached the step")
            yield pid, Path(reached.read_text())
        finally:
            try:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
            except (ProcessLookupError, ChildProcessError):
                pass

    def test_a_live_writer_keeps_its_staging_file_and_finishes(self):
        for act in ("key", "unpair"):
            for step in self.STEPS:
                with self.subTest(act=act, step=step):
                    fleet, pair = self.paired()
                    with self.writer(fleet, pair, act, step) as (pid, staging):
                        before = staging.stat().st_ino, staging.read_bytes()
                        other = fleet.items.store(fleet.root)
                        other.settle_leftovers()
                        with other.intent_directory.hold(fcntl.LOCK_EX) as held:
                            self.assertFalse(held, "clean-up got the files while a writer lives")
                        self.assertEqual(before, (staging.stat().st_ino, staging.read_bytes()))
                        self.assertEqual([], other.foreign_entries())
                        other._reads and other._reads.close()
                        os.kill(pid, signal.SIGUSR1)
                        self.assertEqual(0, os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), "the live writer did not finish")
                    self.off(fleet)
                    self.on(fleet)

    def test_a_dead_writers_staging_file_stops_nothing(self):
        for act in ("key", "unpair"):
            for step in self.STEPS:
                with self.subTest(act=act, step=step):
                    fleet, pair = self.paired()
                    with self.writer(fleet, pair, act, step) as (pid, staging):
                        os.kill(pid, signal.SIGKILL)
                        os.waitpid(pid, 0)
                        self.assertTrue(staging.exists())
                    evidence = self.off(fleet)
                    self.assertNotIn("remove_by_hand", evidence)
                    self.assertFalse(staging.exists())
                    self.on(fleet)

    def test_an_entry_that_no_dead_writer_left_stays_and_is_named(self):
        nonce = "7" * 32
        record = {"version": 2, "slot": "anchor", "nonce": nonce, "state": "issuing", "expected": "absent", "successor": nonce}
        whole = json.dumps(record, sort_keys=True).encode("ascii")
        fence = json.dumps({"version": 1, "slot": "anchor", "state": "absent"}, sort_keys=True).encode("ascii")

        def plain(folder, name, data, mode=0o600):
            (folder / name).write_bytes(data)
            (folder / name).chmod(mode)
            return folder / name

        def linked(folder):
            path = plain(folder, f".{nonce}.staging", whole)
            os.link(path, folder.parent / "elsewhere")
            return path

        def symlink(folder):
            (folder.parent / "target").write_bytes(b"")
            (folder / f".{nonce}.staging").symlink_to(folder.parent / "target")
            return folder / f".{nonce}.staging"

        cases = {
            "a foreign name": lambda folder: plain(folder, "notes.txt", b""),
            "nearly the name": lambda folder: plain(folder, f".{nonce}.staging2", whole),
            "two unrelated links": linked,
            "content that is no prefix": lambda folder: plain(folder, f".{nonce}.staging", b"{}"),
            "another writer's nonce": lambda folder: plain(folder, f".{'8' * 32}.staging", whole),
            "another writer's removal": lambda folder: plain(
                folder, f".{'8' * 32}.staging", json.dumps(dict(record, expected="9" * 32, successor="absent"), sort_keys=True).encode("ascii")),
            "an intent under a fence name": lambda folder: plain(folder, f".{nonce}.fence-staging", whole),
            "a fence under an intent name": lambda folder: plain(folder, f".{nonce}.staging", fence),
            "more than one record": lambda folder: plain(folder, f".{nonce}.staging", whole + b" "),
            "another mode": lambda folder: plain(folder, f".{nonce}.staging", b"", 0o644),
            "a symbolic link": symlink,
        }
        for label, plant in cases.items():
            with self.subTest(entry=label):
                fleet = self.fleet()
                self.on(fleet)
                path = plant(fleet.store.intents)
                before = path.lstat().st_ino, path.read_bytes()
                for _ in range(2):
                    code, evidence = fleet.turn("disable")
                    self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
                    self.assertEqual(1, len(evidence["remove_by_hand"]), evidence)
                    self.assertIn(str(path), evidence["remove_by_hand"][0])
                self.assertEqual(before, (path.lstat().st_ino, path.read_bytes()))
                path.unlink()
                self.off(fleet)
                self.on(fleet)

    def test_a_folder_without_its_whole_owner_record_is_finished(self):
        """`ensure` makes the folder and then its record. A kill between leaves the folder, or the start of the record."""
        for count in (None, 0, 1, 40, -1):
            with self.subTest(bytes=count):
                fleet, image = self.unfinished(1)
                fleet.put(image)
                directory = fleet.store.intent_directory
                directory.path.mkdir(mode=0o700)
                if count is not None:
                    directory.owner.write_bytes(directory._record(directory.path.lstat())[:count])
                    directory.owner.chmod(0o600)
                self.assertEqual("unfinished", directory._identity()[0])
                self.off(fleet, discarded=True)
                self.assertFalse(directory.path.exists() or directory.owner.exists())
                self.on(fleet)

    def test_an_owner_record_that_is_no_start_of_the_right_one_stays_disputed(self):
        for label in ("foreign bytes", "another folder's record", "a folder that holds an entry"):
            with self.subTest(owner=label):
                fleet, image = self.unfinished(1)
                fleet.put(image)
                directory = fleet.store.intent_directory
                directory.path.mkdir(mode=0o700)
                whole = directory._record(directory.path.lstat())
                data = {"foreign bytes": b"{}", "another folder's record": directory._record(fleet.cross.lstat())[:-1]}.get(label, whole[:20])
                self.assertEqual(label == "a folder that holds an entry", whole.startswith(data))
                directory.owner.write_bytes(data)
                directory.owner.chmod(0o600)
                if label == "a folder that holds an entry":
                    (directory.path / "entry").write_bytes(b"")
                self.assertNotEqual(0, fleet.turn("disable")[0])
                self.assertEqual(data, directory.owner.read_bytes())

    def test_a_short_published_record_stays_disputed(self):
        for suffix in ("fence", "intent"):
            with self.subTest(record=suffix):
                fleet = self.fleet()
                self.on(fleet)
                path = fleet.store._intent_path("sentinel").with_suffix("." + suffix)
                path.write_bytes(path.read_bytes()[:20] if suffix == "fence" else b'{"expected": "abs')
                path.chmod(0o600)
                before = path.read_bytes()
                code, evidence = fleet.turn("disable")
                self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
                self.assertEqual(before, path.read_bytes())
                self.assertNotIn("remove_by_hand", evidence)

    def test_a_writer_gives_up_without_a_staging_file_while_clean_up_holds_the_files(self):
        fleet = self.fleet()
        self.on(fleet)
        other = fleet.items.store(fleet.root)
        before = sorted(os.listdir(fleet.store.intents))
        with other.intent_directory.hold(fcntl.LOCK_EX) as held, patch.object(cross_keystore, "_WRITER_WAIT", 0.1),\
                patch.object(fleet.store, "_issue_recorded", side_effect=AssertionError("it wrote")):
            self.assertTrue(held)
            self.assertIs(WriteOutcome.UNKNOWN, fleet.store.replace("pair/" + "a" * 32, None, b"value"))
        self.assertEqual(before, sorted(os.listdir(fleet.store.intents)))
        self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("pair/" + "a" * 32, None, b"value"))

    def test_the_folder_is_never_retired_beside_a_live_writer(self):
        """The writer has the shared lock and no staging file yet, so the folder still looks ready to go."""
        fleet = self.fleet()
        directory, write, tried = fleet.items.store(fleet.root).intent_directory, fleet.store._replace, []

        def paused(*args):
            self.assertEqual([], directory._retirable())
            with self.assertRaises(OSError) as busy:
                directory.remove()
            tried.append(str(busy.exception))
            self.assertTrue(directory.path.is_dir() and directory.owner.exists())
            return write(*args)

        with patch.object(fleet.store, "_replace", paused):
            self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("sentinel", None, b"value"))
        self.assertEqual(["a live writer still holds the cross key-store files"], tried)
        self.assertEqual(b"value", fleet.store.observe("sentinel").value)
        self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("sentinel", b"value", None))
        directory.remove()
        self.assertFalse(directory.path.exists() or directory.owner.exists())

    def test_a_writer_that_waited_through_a_retirement_writes_nothing(self):
        """`disable` retires the folder and its record, and a later enable makes new ones under the same names."""
        fleet = self.fleet()
        directory = fleet.store.intent_directory
        self.assertTrue(directory.ensure())
        result = []
        with fleet.items.store(fleet.root).intent_directory.hold(fcntl.LOCK_EX) as held:
            self.assertTrue(held)
            waiting = threading.Thread(target=lambda: result.append(fleet.store.replace("sentinel", None, b"value")))
            opened, real = threading.Event(), os.open

            def watched(path, *args, **kwargs):
                descriptor = real(path, *args, **kwargs)
                if threading.current_thread() is waiting and not args[0] & os.O_CREAT and path == directory.owner:
                    opened.count = getattr(opened, "count", 0) + 1
                    if opened.count == 2:  # `ensure` reads the record once, then the writer opens it to wait.
                        opened.set()
                return descriptor

            with patch.object(cross_keystore.os, "open", watched):
                waiting.start()
                self.assertTrue(opened.wait(10))
                directory._retire()
                self.assertTrue(directory.ensure())
        waiting.join(10)
        self.assertEqual([WriteOutcome.UNKNOWN], result)
        self.assertEqual([], os.listdir(directory.path))

    def test_the_line_of_sends_does_not_stop_a_writer(self):
        """R12 Am5.7: a send holds the folder itself for up to a minute, and may write to the store in that time."""
        fleet = self.fleet()
        self.on(fleet)
        folder = os.open(fleet.store.intents, os.O_RDONLY)
        self.addCleanup(os.close, folder)
        fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with patch.object(cross_keystore, "_WRITER_WAIT", 0):
            self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("pair/" + "a" * 32, None, b"value"))

    def test_no_helper_inherits_the_writers_lock(self):
        fleet = self.fleet()
        self.on(fleet)
        owner, run, seen = fleet.store.intent_directory.owner, fleet.store._run, []

        def watched(args, payload=b"", pass_fds=()):
            for descriptor in range(3, 256):
                try:
                    if os.path.samestat(os.fstat(descriptor), owner.stat()):
                        seen.append((os.get_inheritable(descriptor), descriptor in pass_fds))
                except OSError:
                    continue
            return run(args, payload, pass_fds)

        with patch.object(fleet.store, "_run", watched):
            self.assertIs(WriteOutcome.APPLIED, fleet.store.replace("pair/" + "a" * 32, None, b"value"))
        self.assertEqual([(False, False)], seen)


class PairingWindowTests(UnfinishedCase):
    """A window or channel token cut short was never shown to anyone (R8.1, 2026-12-23)."""

    def ready(self):
        from floati.cross_channel import KEY, channel_directory
        from floati.cross_pair_installed import WINDOW_RECORD

        fleet = self.fleet()
        self.on(fleet)
        made = []
        self.addCleanup(lambda: [shutil.rmtree(folder, ignore_errors=True) for folder in made])
        fleet.sockets = lambda: made.append(channel_directory(fleet.cross))
        return fleet, fleet.cross / WINDOW_RECORD, fleet.cross / KEY

    @contextmanager
    def window(self, fleet):
        """One real window: an opening, a bound socket and its published record."""
        import socket
        from floati.cross_pair_adapter import PairWindow
        from floati.cross_pair_installed import publish_window, window_directory
        from floati.cross_pair_storage import JournalOpenings

        openings = JournalOpenings(fleet.case.journal(fleet.root, fleet.store))
        opening = openings.open("S")
        path = window_directory(fleet.root) / (os.urandom(4).hex() + ".sock")
        fleet.sockets()  # Outside the test's own folder, so its cleanup needs the name.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            path.chmod(0o600)
            listener.listen(1)
            try:
                with publish_window(fleet.root, opening, PairWindow.capture(path, time.monotonic() + 20)):
                    yield fleet.cross / "pair-window"
            finally:
                path.unlink() if path.exists() else None
                openings.close(opening)

    def write(self, path, data):
        path.write_bytes(data)
        path.chmod(0o600)

    def record(self):
        fleet, record, _ = self.ready()
        with self.window(fleet) as published:
            return published.read_bytes()

    def test_a_short_window_record_is_replaced_by_the_next_window_and_removed_by_disable(self):
        whole = self.record()
        for count in (0, 1, 19, 60, len(whole) // 2, len(whole) - 1):
            with self.subTest(bytes=count):
                fleet, record, _ = self.ready()
                self.write(record, whole[:count])
                with self.window(fleet) as published:
                    self.assertGreater(published.stat().st_size, count)
                self.assertFalse(record.exists())
                self.write(record, whole[:count])
                self.off(fleet)
                self.assertFalse(record.exists())
                self.on(fleet)

    def test_a_short_channel_token_is_replaced_by_the_next_window_and_removed_by_disable(self):
        for count in (0, 1, 31):
            with self.subTest(bytes=count):
                fleet, _, key = self.ready()
                self.write(key, b"a" * count)
                with self.window(fleet):
                    self.assertRegex(key.read_bytes(), rb"\A[0-9a-f]{32}\Z")
                self.write(key, b"a" * count)
                self.off(fleet)
                self.assertFalse(key.exists())
                self.on(fleet)

    def test_a_window_whose_publication_failed_leaves_nothing(self):
        from floati import cross_pair_installed

        fleet, record, _ = self.ready()
        create = cross_pair_installed._create
        for count in (0, 40, None):
            def full(fd, name, data):
                if name != record.name:
                    return create(fd, name, data)
                self.write(record, data[:count])
                raise OSError(errno.ENOSPC, "injected")

            with self.subTest(bytes=count):
                with patch.object(cross_pair_installed, "_create", full), self.assertRaises(OSError), self.window(fleet):
                    self.fail("published")
                self.assertFalse(record.exists())
                with self.window(fleet):
                    pass

    def test_a_file_that_is_no_unfinished_window_stays_and_is_named(self):
        whole = self.record()
        for which, data in (("record", b"{}"), ("record", whole + b"x"), ("record", whole.replace(b'"pid"', b'"pie"')[:-9]),
                            ("token", b"not hexadecimal"), ("token", b"a" * 33)):
            with self.subTest(file=which, data=data[:20]):
                fleet, record, key = self.ready()
                path = record if which == "record" else key
                self.write(path, data)
                with self.assertRaises(ProtocolRefusal) as caught, self.window(fleet):
                    self.fail("published")
                self.assertIn(caught.exception.code, {"cross_endpoint_unproved", "cross_channel_unavailable"})
                code, evidence = fleet.turn("disable")
                self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
                self.assertIn(str(path), " ".join(evidence["remove_by_hand"]))
                self.assertEqual(data, path.read_bytes())
                path.unlink()
                self.off(fleet)

    def test_a_short_token_that_a_published_record_depends_on_is_damaged_not_unfinished(self):
        whole = self.record()
        fleet, record, key = self.ready()
        self.write(record, whole)
        self.write(key, b"abc")
        code, evidence = fleet.turn("disable")
        self.assertEqual((35, "pending"), (code, evidence["state"]), evidence)
        self.assertIn(str(key), " ".join(evidence["remove_by_hand"]))
        self.assertEqual((whole, b"abc"), (record.read_bytes(), key.read_bytes()))


if __name__ == "__main__":
    unittest.main()
