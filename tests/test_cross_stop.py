"""Unattended local stop, measured teardown and later observations (R12.4, O4)."""
import fcntl
import os
import shlex
import shutil
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from unittest.mock import patch

from floati import cross_optin, tui
from floati.cli import main
from floati.cross_authority import Capability
from floati.cross_journal import CrossJournal
from floati.root import FloatiRoot
from floati.tui_render import render_frame
from tests import test_cross_optin as fixtures


PENDING = "Floati recorded the stop. Removal is unfinished."
NOTICE_UNKNOWN = "Floati could not confirm whether the other machines were notified."
CONDITION = "Check that this is the current folder and the same enable before you retry."
EARLIER = "This record describes an earlier stop."
PLAIN = "For the full record, run the same board command with --no-animation."
UNKNOWN = "Floati could not verify the current state."
UNPROVED = "Floati could not confirm that other machines are refused."
OFF = "Cross-machine is off for this folder."
BOARD = "The board does not read the key store. To see whether cross-machine is on, run"
WAS_OFF = "Cross-machine was turned off for this folder. To check that it is still off, run"
INVENTORY = "Floati could not confirm which items remain."
DENIAL = "The key store confirmed the anchor was absent."
FINISHED = "Floati verified removal when it finished the stop. The pairing history and one marker remain."
NOTICE = ("Other machines were not notified. If any of them still list a pairing with this machine, "
          "unpair it there too.")


class StopTests(unittest.TestCase):
    def setUp(self):
        self.case = fixtures.InstalledPairingTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.root, self.store = self.case.enabled()
        self.home = self.root.tenant_home
        self.folder = self.home / "cross"
        self.first, = self.case.starts(self.root)
        self.retry = ["floati", "cross", "disable", "--root", str(self.home)]

    def disk(self):
        return CrossJournal.for_root(self.root).inspect_disk()

    def turn(self, verb):
        with self.case.backend(self.root, self.store):
            return self.case.run_cli(self.root, verb)

    def readers(self, expected, root=None):
        root = root or self.root
        before = self.disk()
        with self.case.backend(root, self.store):
            code, status = self.case.run_cli(root, "status")
        self.assertEqual(expected, (code, status["journal"], status["pending"]))
        out = StringIO()
        with patch.object(cross_optin, "open_backend", side_effect=AssertionError("board opened a store")),\
                patch.object(tui, "run_board", wraps=lambda **kw: run(output_stream=out, **kw)), redirect_stdout(out):
            self.assertEqual(0, main(["board", "--root", str(root.tenant_home), "--no-animation"]))
            model = tui.model_from_root(root)
        frame = render_frame(model, 80, 40, selected=0, color=False)
        self.assertLessEqual(max(map(len, frame.splitlines())), 80)
        command = shlex.join(["floati", "cross", "status", "--root", str(root.tenant_home)])
        if len(command) > 78 and command in model.cross_stop:
            narrow = " ".join(frame.replace("│", " ").split())
            self.assertIn(PLAIN, narrow)
            self.assertNotIn("To check that it is still off, run", narrow)
            self.assertNotIn(BOARD, narrow)
            self.assertNotIn(command, narrow)
            # Exercise the complete record even with a long temporary root.
            frame = render_frame(model, len(command) + 2, 40, selected=0, color=False)
            self.assertIn(command, frame)
        self.assertEqual(before.records, self.disk().records)
        return {"status": " ".join([status.get("copy", ""), *status.get("stop", []), *status.get("stop_detail", [])]).strip(), "plain": " ".join(out.getvalue().split()),
                "interactive": " ".join(frame.replace("│", " ").split())}

    def test_stop_closure_receipt_new_enable_and_restored_backup(self):
        case, root, store = self.case, self.root, self.store
        backup = case.backup(root, "before")
        staged = case.crashed_ceremony(root, store)
        foreign = staged.parent / ("0" * 32)
        foreign.mkdir(mode=0o700)
        note = foreign / "notes.txt"
        note.write_bytes(b"unrelated")

        def contents():
            return {p.name: (p.read_bytes(), p.stat().st_mode, p.stat().st_ino) for p in staged.iterdir()}

        original = contents()
        opened, = [r for r in self.disk().records if r["kind"] == "cross_ceremony_opened"]
        self.assertEqual(staged.name, opened["ceremony_token"])
        before = self.readers((0, "published", False))
        fd = os.open(staged.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            code, held = self.turn("disable")
            self.assertEqual((35, "receipt", None, self.retry), (code, held["step"], held["inventory"], held["retry"]))
            view = self.disk()
            stop, close = view.records[-2:]
            self.assertEqual(("disable_started", "disabled"), (stop["phase"], close["cause"]))
            self.assertEqual("cross_ceremony_closed", close["kind"])
            for row in (stop, close):
                self.assertEqual(self.first, (row["enable_id"], row["enable_generation"]))
            for key in ("ceremony_id", "ceremony_token"):
                self.assertEqual(opened[key], close[key])
            self.assertEqual((*self.first, stop["trust_count"], stop["trust_head"]), store.anchor.read().trust)
            self.assertEqual(view.records, case.journal(root, store).read_committed().records)
            pending = self.readers((0, "published", False))
            self.assertEqual(original, contents())
            self.assertEqual(b"unrelated", note.read_bytes())
        finally:
            os.close(fd)
        code, done = self.turn("disable")
        self.assertEqual((0, "confirmed", "complete"), (code, done["independent_denial"], done["physical_teardown"]))
        receipt, complete = self.disk().records[-2:]
        self.assertEqual(("cross_teardown_receipt", "disable_complete"), (receipt["kind"], complete["phase"]))
        for row in (receipt, complete):
            self.assertEqual(self.first, (row["enable_id"], row["enable_generation"]))
        self.assertEqual({"unit_absent", "unit_not_loadable", "no_listener", "no_live_endpoint"},
                         {k for k, v in receipt["checks"].items() if v is True})
        self.assertEqual({"anchor", "ballast", "configuration", "gate", "sentinel", "store-intents", "unit"},
                         {i["item"] for i in receipt["items"] if i["class"] == "confirmed_absent"})
        self.assertEqual([], receipt["notices"])
        self.assertEqual("CONFIRMED_ABSENT", store.observe("anchor").outcome.name)
        self.assertEqual([foreign], list(staged.parent.iterdir()))
        finished = self.readers((0, "published", False))
        first_view = self.disk()
        first_copy = case.backup(root, "first-completion")
        self.assertEqual(0, case.turn(root, store, "enable")[0])
        second = case.starts(root)[-1]
        self.assertNotEqual(self.first[0], second[0])
        self.assertEqual(2, second[1])
        historical = self.readers((0, "published", False))
        journal = case.journal(root, store)
        self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"))["state"])
        self.assertFalse(any(r["kind"] == "cross_ceremony_closed" for r in self.disk().records))
        compacted = self.readers((0, "published", False))
        current = case.directory / "current"
        self.folder.rename(current)
        try:
            shutil.copytree(backup, self.folder)
            anchor = store.anchor.read()
            code, mismatch = self.turn("disable")
            self.assertEqual((35, "cross_trust_anchor_mismatch"), (code, mismatch["code"]))
            self.assertEqual(anchor, store.anchor.read())
            self.assertFalse(any(r.get("phase") == "disable_started" for r in self.disk().records))
            restored = self.readers((35, "pending", True))
        finally:
            self.folder.rename(case.directory / "old")
            current.rename(self.folder)
        self.assertEqual(0, self.turn("disable")[0])
        self.assertEqual(b"unrelated", note.read_bytes())

        # Both completions agree with an absent anchor. Only the retained
        # second view tells this fixture that the restored first one is old.
        final_view = self.disk()
        self.assertNotEqual(first_view.head_sha256, final_view.head_sha256)
        self.assertEqual(second, case.starts(root)[-1])
        final = self.readers((0, "published", False))
        self.folder.rename(current)
        try:
            shutil.copytree(first_copy, self.folder)
            self.assertEqual(first_view, self.disk())
            self.assertEqual("CONFIRMED_ABSENT", store.observe("anchor").outcome.name)
            # It is off, whichever copy says so: the store is empty. The facts are those of this copy's own stop.
            rollback = self.readers((0, "published", False))
        finally:
            self.folder.rename(case.directory / "old-completion")
            current.rename(self.folder)
        self.assertEqual(final_view, self.disk())
        self.assertEqual("CONFIRMED_ABSENT", store.observe("anchor").outcome.name)
        self.assertEqual(b"unrelated", note.read_bytes())
        for reads, recorded, other in ((rollback, self.first, second), (final, second, self.first)):
            for reader, text in reads.items():
                with self.subTest(reader=reader, recorded_generation=recorded[1]):
                    self.assertNotIn(other[0], text)
                    record = f"Local record for enable {recorded[0]}, generation {recorded[1]}."
                    proved, unproved = (OFF, DENIAL, record, FINISHED, "At measurement"), (WAS_OFF, BOARD)
                    if reader != "status":  # Only status looks at the store, and only it carries the record.
                        proved, unproved = (WAS_OFF,), (*proved, BOARD)
                    for line in proved:
                        self.assertIn(line, text)
                    for claim in (*unproved, UNKNOWN, UNPROVED, "floati cross disable", "Next step",
                                  "items still to verify", "Everything that turning it on created was removed"):
                        self.assertNotIn(claim, text)

        for label, reads in (("healthy", before), ("restored", restored)):
            for reader, text in reads.items():
                with self.subTest(label=label, reader=reader):
                    self.assertNotIn("stop for", text)
                    self.assertNotIn("confirm the stop", text)
                    self.assertNotIn("floati cross disable", text)
                    self.assertNotIn(OFF, text)
                    if label == "restored" or reader != "status":
                        self.assertIn(UNKNOWN if reader == "status" else BOARD, text)
        with self.subTest(label="mismatch"):
            self.assertIn("use the current copy", mismatch["remedy"])
            self.assertEqual(["Floati could not confirm the stop."], mismatch.get("stop"))
        for label, reads in (("pending", dict(pending, disable=" ".join(held.get("stop", [])))),
                             ("complete", dict(finished, disable=" ".join(done.get("stop_detail", [])))),
                             ("earlier", historical), ("compacted", compacted)):
            for reader, text in reads.items():
                with self.subTest(label=label, reader=reader):
                    if label == "complete" and reader in ("plain", "interactive"):
                        self.assertIn(WAS_OFF, text)
                        for detail in (self.first[0], "Time unknown", FINISHED, NOTICE, UNKNOWN, OFF, "floati cross disable"):
                            self.assertNotIn(detail, text)
                        continue
                    title = "Earlier stop" if label in ("earlier", "compacted") else "Cross-machine stop"
                    self.assertIn(f"{title} for {self.home}. Time unknown.", text)
                    self.assertIn(self.first[0], text)
                    self.assertIn("generation 1", text)
                    self.assertNotIn(second[0], text)
                    self.assertNotIn(opened["ceremony_token"], text)
                    if title == "Earlier stop":
                        self.assertIn(EARLIER, text)
                        self.assertNotIn(NOTICE, text)
                    else:
                        self.assertIn(NOTICE, text)
                    if label == "pending":
                        for line in (PENDING, INVENTORY, "Next step", "receipt",
                                     UNPROVED):
                            self.assertIn(line, text)
                        if reader != "interactive" or len(shlex.join(self.retry)) <= 78:
                            self.assertIn(shlex.join(self.retry), text)
                        self.assertNotIn(FINISHED, text)
                    else:
                        self.assertIn(FINISHED, text)
                        self.assertIn(done["kept"]["why"], text)
                        self.assertNotIn("floati cross disable", text)
                        if reader == "disable":
                            self.assertIn(DENIAL, text)
                    if label == "complete" and reader == "status":
                        self.assertTrue(text.startswith(OFF))
                        self.assertIn(DENIAL, text)
                        self.assertNotIn(UNKNOWN, text)
                    elif reader != "disable":
                        self.assertIn(UNKNOWN if reader == "status" or label == "pending" else BOARD, text)
                        self.assertNotIn(DENIAL, text)
                        self.assertNotIn(OFF, text)

    def test_live_measurement_and_replay_are_distinct(self):
        checks = dict(unit_absent=True, unit_not_loadable=True, no_listener=False, no_live_endpoint=True)
        with patch.object(cross_optin.InstalledInventory, "checks", return_value=checks):
            code, live = self.turn("disable")
        self.assertEqual((35, "confirmed", checks), (code, live["independent_denial"], live["checks"]))
        left = [i["item"] for i in live["inventory"] if i["class"] == "unproved"]
        self.assertIn("configuration", left)
        later = self.readers((35, "pending", True))
        code, done = self.turn("disable")
        self.assertEqual(0, code)
        code, repeat = self.turn("disable")
        self.assertEqual((0, done["receipt"]), (code, repeat["receipt"]))
        self.assertIn(DENIAL, live.get("stop", []))
        self.assertEqual(["configuration", "unit"], left)
        self.assertIn("2 items still to verify", " ".join(live["stop"]))
        for item in left:
            self.assertIn(item, " ".join(live["stop"]))
        self.assertIn("no_listener failed", " ".join(live["stop"]))
        for text in later.values():
            self.assertIn(INVENTORY, text)
            self.assertNotIn(DENIAL, text)
        self.assertEqual((OFF, OFF), (done["copy"], repeat["copy"]))
        self.assertNotIn(UNKNOWN, repeat["stop_detail"])
        self.assertEqual("confirmed", repeat["independent_denial"])
        self.assertIn(DENIAL, repeat["stop_detail"])
        self.assertNotIn(UNPROVED, repeat["stop_detail"])

    def test_no_stop_from_foreign_folder_or_unsealed_tail(self):
        with self.case.backend(self.root, self.store):
            self.assertEqual(0, self.case.run_cli(self.root, "disable", "--dry-run")[0])
        prefix = self.disk()
        checkpoint = {p: p.read_bytes() for p in (self.folder / "journal.commit", self.folder / "journal.commit.seal")}
        self.assertEqual(0, self.turn("disable")[0])
        foreign = FloatiRoot.open_direct_home(self.case.directory / "other", create=True)
        shutil.copytree(self.folder, foreign.tenant_home / "cross")
        for text in self.readers((35, "pending", True), foreign).values():
            self.assertNotIn(self.first[0], text)
            self.assertNotIn(FINISHED, text)
        for path, content in checkpoint.items():
            path.write_bytes(content)
        self.assertEqual(prefix.records, self.disk().records)
        for text in self.readers((35, "pending", True)).values():
            self.assertNotIn(PENDING, text)
            self.assertNotIn(FINISHED, text)

    def test_stop_only_redraw_on_cached_board(self):
        before = tui.model_from_root(self.root)
        self.assertEqual(0, self.turn("disable")[0])
        with patch.object(tui, "_model_from_root_full", side_effect=AssertionError("missed warm board")):
            after = tui.model_from_root(self.root)
        self.assertEqual(before.to_snapshot().keys(), after.to_snapshot().keys())
        self.assertNotIn("cross_stop", after.to_snapshot())
        before = replace(after, cross_stop=before.cross_stop)
        self.assertNotEqual(tui.state_signature(before), tui.state_signature(after))
        class TTY(StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return 92

        output = TTY()
        events = iter((tui.BoardModelEvent(after), tui.BoardResizeEvent(), tui.BoardResizeEvent(), "q"))
        sizes = [os.terminal_size((width, height)) for width, height in ((120, 40), (120, 40), (40, 24), (120, 40))]
        with patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}),\
                patch.object(tui.termios, "tcgetattr", return_value=[]), patch.object(tui.termios, "tcsetattr"),\
                patch.object(tui.tty, "setcbreak"), patch.object(tui.shutil, "get_terminal_size",
                                                              side_effect=sizes):
            self.assertEqual(0, run(model_loader=lambda: before, read_event=lambda _: next(events),
                                    input_stream=TTY(), output_stream=output, terminal_response=b"\x1b[?1;2c"))
        rendered = output.getvalue().split("HARBOR BOARD")
        self.assertEqual(5, len(rendered))
        self.assertIn(WAS_OFF.split(". ")[0], rendered[-3])
        self.assertIn(PLAIN, " ".join(rendered[-2].replace("│", " ").split()))
        self.assertNotIn("still off, run", rendered[-2])
        self.assertIn(WAS_OFF.split(". ")[0], rendered[-1])


    def test_scope_order_measurements_and_notices(self):
        self.assertEqual(0, self.turn("disable")[0])
        rows = list(self.disk().records)
        stop, receipt, end = rows[-3:]
        self.assertEqual("disable_started", stop["phase"])
        from floati.cross_stop import stop_lines

        def show(*tail):
            return stop_lines(self.root, rows[:-3] + list(tail))

        self.assertIn(FINISHED, show(stop, receipt, end))
        for variant in ((stop, end), (stop, receipt), (stop, end, receipt),
                        (stop, dict(receipt, enable_generation=2), end),
                        (stop, dict(receipt, enable_id="0" * 32), end),
                        (stop, receipt, dict(end, enable_generation=2)),
                        (stop, dict(receipt, checks=dict(receipt["checks"], no_listener=False)), end),
                        (stop, dict(receipt, checks={}), end),
                        (stop, dict(receipt, items=receipt["items"][1:]), end),
                        (stop, dict(receipt, outcome="pending"), end)):
            self.assertNotIn(FINISHED, show(*variant))
        self.assertNotIn(PENDING, show(dict(stop, enable_generation=2)))
        self.assertNotIn(NOTICE, show(stop, dict(receipt, notices=[
            {"pair_id": "0" * 32, "outcome": "notified"}]), end))
        self.assertIn("disable_complete", " ".join(show(stop, receipt)))

    def test_an_interrupted_attempt_cannot_borrow_a_racing_receipt(self):
        # Another invocation can finish after the first one releases the journal
        # and before its presentation read. Only the later receipt has all checks.
        original = CrossJournal.teardown_disable

        def race(journal, *args, **kwargs):
            with patch.object(cross_optin.InstalledInventory, "checks", return_value={"no_listener": False}):
                outcome = original(journal, *args, **kwargs)
            self.assertEqual("interrupted", outcome["state"])
            self.assertEqual("complete", original(journal, *args, effects=kwargs["effects"])["state"])
            return outcome

        with patch.object(CrossJournal, "teardown_disable", race):
            code, result = self.turn("disable")
        self.assertEqual((35, False), (code, result["checks"]["no_listener"]))
        self.assertNotIn("retry", result)
        self.assertNotIn(FINISHED, result["stop"])
        self.assertNotIn("floati cross disable", " ".join(result["stop"]))
        self.assertIn(FINISHED, self.readers((0, "published", False))["status"])

    def test_live_no_notice_with_a_pair_preserves_the_unknown_outcome(self):
        pair, _ = self.case.paired(self.root, self.store, "peer")
        code, result = self.turn("disable")
        self.assertEqual(0, code)
        self.assertEqual([{"pair_id": pair, "outcome": "UNKNOWN"}], result["receipt"]["notices"])
        self.assertIn(NOTICE, result["stop_detail"])
        self.assertTrue(result["stop"][-1].startswith("Other machines were not told."))
        self.assertNotIn(pair, " ".join(result["stop"]))

    def test_compacted_installed_receipt_needs_each_item(self):
        from floati.cross_stop import stop_lines
        from floati.cross_records import priced_frame
        from floati.cross_coordinates import semantic

        pair, _ = self.case.paired(self.root, self.store, "peer")
        self.case.crashed_ceremony(self.root, self.store)
        self.assertEqual(0, self.turn("disable")[0])
        self.assertEqual(0, self.case.turn(self.root, self.store, "enable")[0])
        journal = self.case.journal(self.root, self.store)
        self.assertEqual("compacted", journal.compact(Capability("L", verb="compact"))["state"])
        rows = list(self.disk().records)
        receipt, = [row for row in rows if row["kind"] == "cross_teardown_receipt"]
        self.assertIn(FINISHED, stop_lines(self.root, rows))
        self.assertIn(EARLIER, stop_lines(self.root, rows))
        for name in ("store-intents", "pair:" + pair):
            with self.subTest(item=name.split(":")[0]):
                # Detached copies only. Even a well-shaped receipt can omit
                # evidence that this installation had to measure.
                shorter = dict(receipt, items=[i for i in receipt["items"] if i["item"] != name])
                self.assertEqual(len(receipt["items"]) - 1, len(shorter["items"]))
                priced_frame(semantic(shorter), shorter["seq"], shorter["prev"])
                variant = [shorter if row is receipt else row for row in rows]
                self.assertNotIn(FINISHED, stop_lines(self.root, variant))

    def test_board_missing_corrupt_busy_and_nonregular_inputs(self):
        from floati.cross_stop import board_stop

        other = FloatiRoot.open_direct_home(self.case.directory / "empty", create=True)
        self.assertFalse(board_stop(other))
        self.assertFalse((other.tenant_home / "cross").exists())
        self.assertEqual(0, self.turn("disable")[0])
        unread = ("Floati could not read the cross-machine folder. Messages from other machines may be waiting.",
                  "To see its state, run", shlex.join(["floati", "cross", "status", "--root", str(self.root.tenant_home)]))
        with (self.folder / "journal.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertEqual(unread, board_stop(self.root))
        self.assertIn(WAS_OFF, " ".join(board_stop(self.root)))
        unchanged = {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.folder.rglob("*")}
        with patch.object(CrossJournal, "read_stopped", side_effect=AssertionError("enable authority")),\
                patch.object(CrossJournal, "read_committed", side_effect=AssertionError("board admission")),\
                patch.object(os, "fsync", side_effect=AssertionError("board stop sync")):
            self.assertIn(WAS_OFF, " ".join(board_stop(self.root)))
        self.assertEqual(unchanged, {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in self.folder.rglob("*")})
        for name in ("journal.lock", "journal.commit", "journal.commit.seal"):
            path = self.folder / name
            saved = self.case.directory / name
            path.rename(saved)
            try:
                os.mkfifo(path)
                self.assertEqual(unread, board_stop(self.root))
                path.unlink()
                path.symlink_to(saved)
                self.assertEqual(unread, board_stop(self.root))
            finally:
                saved.replace(path)
        (self.folder / "journal.commit").write_bytes(b"broken")
        self.assertEqual(unread, board_stop(self.root))

    def test_retry_uses_only_current_quoted_root(self):
        directory = self.case.directory / "space ' $(false)"
        directory.mkdir()
        self.case.directory = directory
        root, store = self.case.enabled()
        with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=OSError):
            code, result = self.case.turn(root, store, "disable")
        self.assertEqual(35, code)
        command = shlex.join(result["retry"])
        self.assertIn(command, result.get("stop", []))
        model = tui.model_from_root(root)
        self.assertIn(command, tui.render_plain_dump(model, 200))
        self.assertNotIn("floati cross disable", render_frame(model, 40, 50, selected=0, color=False))


    def test_replacement_before_and_after_disk_read_and_failure(self):
        from floati.cross_keystore import encode_store_value, Observation, ReadOutcome
        original = CrossJournal.teardown_disable
        for ordering in ("before", "after", "failure", "encoded"):
            with self.subTest(ordering=ordering):
                root, store = self.case.enabled()
                first, = self.case.starts(root)
                observations = []

                def replace_enable():
                    with patch.object(CrossJournal, "teardown_disable", original):
                        self.assertEqual(0, self.case.turn(root, store, "disable")[0])
                        self.assertEqual(0, self.case.turn(root, store, "enable")[0])
                    second = self.case.starts(root)[-1]
                    self.assertNotEqual(first, second)
                    self.assertEqual(second, store.anchor.read().trust[:2])

                def interrupt(journal, *args, **kwargs):
                    with patch.object(kwargs["effects"], "inventory", side_effect=OSError):
                        result = original(journal, *args, **kwargs)
                    self.assertEqual(("interrupted", "receipt"), (result["state"], result["step"]))
                    inspect = journal.inspect_disk

                    def read():
                        if ordering == "before":
                            replace_enable()
                        snapshot = inspect()
                        if ordering != "before":
                            self.assertEqual(first[0], snapshot.records[-1]["enable_id"])
                            replace_enable()
                        if ordering == "failure":
                            raise OSError
                        observe = store.observe

                        def observed(slot):
                            observations.append(slot)
                            value = observe(slot)
                            if ordering == "encoded":
                                return Observation(ReadOutcome.PRESENT, encode_store_value(value.value))
                            return value

                        store.observe = observed
                        return snapshot

                    journal.inspect_disk = read
                    return result

                with patch.object(CrossJournal, "teardown_disable", interrupt):
                    code, result = self.case.turn(root, store, "disable")
                self.assertEqual(35, code)
                self.assertEqual([] if ordering == "failure" else ["anchor"], observations)
                self.assertNotIn("retry", result)
                self.assertNotIn("floati cross disable", " ".join(result["stop"]))
                self.assertNotIn(DENIAL, result["stop"])
                if ordering == "encoded":
                    self.assertNotIn("opening_sha256", str(result))

    def test_interrupted_history_attribution_and_advice(self):
        pair, _ = self.case.paired(self.root, self.store, "peer")
        with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=OSError):
            code, interrupted = self.turn("disable")
        self.assertEqual(35, code)
        self.assertEqual(self.retry, interrupted["retry"])
        self.assertIn(NOTICE, interrupted["stop"])
        prior = self.case.backup(self.root, "pending")
        later = self.readers((0, "published", False))
        code, done = self.turn("disable")
        self.assertEqual(0, code)
        replay = self.turn("disable")[1]
        self.assertEqual(done["receipt"], replay["receipt"])
        self.assertEqual(0, self.case.turn(self.root, self.store, "enable")[0])
        history = self.readers((0, "published", False))
        self.case.restore(self.root, prior)
        restored = self.readers((35, "pending", True))
        code, disputed = self.turn("disable")
        self.assertEqual(35, code)
        with self.subTest("disputed"):
            self.assertNotIn("retry", disputed)
        with self.subTest("live"):
            self.assertIn(CONDITION, interrupted["stop"])
        self.assertIn(NOTICE, replay["stop_detail"])  # It is off, and no stop ever tells another machine.
        self.assertNotIn(NOTICE_UNKNOWN, replay["stop_detail"])
        for text in [*later.values(), *restored.values()]:
            with self.subTest("later notice"):
                self.assertIn(NOTICE_UNKNOWN, text)
                self.assertNotIn(NOTICE, text)
                if "floati cross disable" in text:
                    self.assertIn(CONDITION, text)
        with self.subTest("restored status"):
            self.assertNotIn("floati cross disable", restored["status"])
        for text in history.values():
            self.assertIn(EARLIER, text)
            self.assertNotIn("unpair it there", text)
            self.assertNotIn(pair, text)

    def test_retry_requires_exact_anchor_scope(self):
        from floati.cross_keystore import Observation, ReadOutcome, encode_store_value
        original = CrossJournal.teardown_disable
        for mode in ("encoded", "head", "generation", "missing", "invalid"):
            with self.subTest(mode=mode):
                root, store = self.case.enabled()

                def interrupt(journal, *args, **kwargs):
                    with patch.object(kwargs["effects"], "inventory", side_effect=OSError):
                        outcome = original(journal, *args, **kwargs)
                    anchor = store.anchor.read()
                    if mode == "head":
                        anchor = replace(anchor, trust=(*anchor.trust[:3], "0" * 64))
                    if mode == "generation":
                        anchor = replace(anchor, generation=anchor.generation + 1)
                    value = b"invalid" if mode == "invalid" else encode_store_value(anchor)
                    observed = (Observation(ReadOutcome.CONFIRMED_ABSENT) if mode == "missing"
                                else Observation(ReadOutcome.PRESENT, value))
                    store.observe = lambda _: observed
                    return outcome

                with patch.object(CrossJournal, "teardown_disable", interrupt):
                    code, result = self.case.turn(root, store, "disable")
                self.assertEqual(35, code)
                self.assertEqual(mode == "encoded", "retry" in result)
                self.assertEqual(mode == "encoded", "floati cross disable" in " ".join(result["stop"]))

    def test_ordinary_watch_first_frame_and_later_event(self):
        watcher = tui.BoardFilesystemWakeup
        frames, watches = [], []
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        owner = self

        def subscribe(path):
            with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=OSError):
                owner.assertEqual(35, owner.turn("disable")[0])
            watches.append(watcher(path))
            return watches[-1]

        class Terminal(StringIO):
            def isatty(self):
                return True

            def fileno(self):
                return read_fd

            def write(self, value):
                if "HARBOR BOARD" in value:
                    frames.append(value)
                    if len(frames) == 1:
                        owner.assertEqual(0, owner.turn("disable")[0])
                        os.write(write_fd, b"q")
                return super().write(value)

        screen = Terminal()
        with patch.dict(os.environ, {"TERM": "xterm", "NO_COLOR": "1"}),\
                patch.object(tui.termios, "tcgetattr", return_value=[]), patch.object(tui.termios, "tcsetattr"),\
                patch.object(tui.tty, "setcbreak"), patch.object(tui.shutil, "get_terminal_size",
                                                              return_value=os.terminal_size((160, 48))),\
                patch.object(tui, "BoardFilesystemWakeup", side_effect=subscribe):
            self.assertEqual(0, run(model_loader=lambda: tui.model_from_root(self.root), model_root=self.home,
                                    input_stream=screen, output_stream=screen, terminal_response=b"\x1b[?1;2c"))
        self.assertEqual(1, len(watches))
        self.assertGreaterEqual(len(frames), 2)
        self.assertIn(WAS_OFF.split(". ")[0], frames[-1])
        self.assertIn(PENDING, frames[0])

    def test_plain_retry_and_small_terminal(self):
        from unicodedata import east_asian_width
        directory = self.case.directory / ("space  ' $(false) " + "a" * 85)
        directory.mkdir()
        self.case.directory = directory
        root, store = self.case.enabled()
        with patch.object(cross_optin.InstalledInventory, "inventory", side_effect=OSError):
            code, pending = self.case.turn(root, store, "disable")
        self.assertEqual(35, code)
        command = shlex.join(pending["retry"])
        self.assertGreater(len(command), 120)
        out = StringIO()
        with patch.object(tui, "run_board", wraps=lambda **kw: run(output_stream=out, **kw)):
            self.assertEqual(0, main(["board", "--root", str(root.tenant_home), "--no-animation"]))
        with self.subTest("plain"):
            self.assertIn(command, out.getvalue().splitlines())
            self.assertIn(CONDITION, out.getvalue())
        for status in ("pending", "finished"):
            if status == "finished":
                self.assertEqual(0, self.case.turn(root, store, "disable")[0])
            model = tui.model_from_root(root)
            for width, height in ((40, 24), (80, 24), (220, 48), (40, 24)):
                with self.subTest(status=status, width=width):
                    frame = render_frame(model, width, height, selected=0, color=False)
                    self.assertLessEqual(len(frame.splitlines()), height)
                    for row in frame.splitlines():
                        self.assertLessEqual(sum(2 if east_asian_width(c) in ("F", "W") else 1 for c in row), width)
                    text = " ".join(frame.replace("│", " ").split())
                    self.assertIn(WAS_OFF.split(" To ")[0] if status == "finished" else UNKNOWN, text)
                    if width < 200:
                        self.assertIn(PLAIN, text)
                        self.assertNotIn("floati cross disable", frame)
                        self.assertNotIn("still off, run", text)  # Nothing to run is on this screen.
                    elif status == "finished":
                        self.assertIn(WAS_OFF, text)
                        self.assertIn(shlex.join(["floati", "cross", "status", *pending["retry"][3:]]), frame)
                    else:
                        self.assertIn(command, frame)

    def test_watch_is_closed_on_stop_refresh_failure(self):
        from floati import cross_stop

        model = tui.model_from_root(self.root)
        registered = []
        original = tui.BoardFilesystemWakeup

        def register(path):
            watch = original(path)
            registered.append(watch.fileno())
            return watch

        with patch.dict(os.environ, {"TERM": "xterm"}), patch.object(tui, "_interactive", return_value=True),\
                patch.object(tui.termios, "tcgetattr", return_value=[]),\
                patch.object(tui, "BoardFilesystemWakeup", side_effect=register),\
                patch.object(cross_stop, "board_stop", side_effect=OSError("fixture refresh")):
            with self.assertRaisesRegex(OSError, "fixture refresh"):
                run(model_loader=lambda: model, model_root=self.home, output_stream=StringIO())
        self.assertEqual(1, len(registered))
        with self.assertRaises(OSError):
            os.fstat(registered[0])

run = tui.run_board
