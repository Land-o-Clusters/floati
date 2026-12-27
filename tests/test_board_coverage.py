"""Ordinary board watches and stop guidance at physical viewport boundaries."""
from contextlib import contextmanager
from dataclasses import replace
import errno
import os
from pathlib import Path
import select
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from floati import cross_stop as stop, tui, tui_render
from tests import test_host_watch_binding_gap as binding, test_tui_render as rendering
from tests.readiness import wait_readable
from tests.temp_roots import REAL_TEMP_ROOT


class _Queue:
    """Only charge actual watcher opens. Deliver events by registered vnode."""

    def __init__(self, limit):
        self.limit = limit
        self.live = set()
        self.armed = set()
        self.pending = []
        self.closed = False
        self.peak = 0
        self.register = lambda fd: None
        self._open = os.open
        self._close = os.close

    def acquire(self, *args, **kwargs):
        if len(self.live) >= self.limit:
            raise OSError(errno.EMFILE, "fixture watch budget")
        fd = self._open(*args, **kwargs)
        self.live.add(fd)
        self.peak = max(self.peak, len(self.live))
        return fd

    def release(self, fd):
        self.live.remove(fd)
        self.armed.discard(fd)
        self._close(fd)

    def control(self, events, count, timeout):
        if events:
            for event in events:
                fd = event.args[0]
                self.register(fd)
                self.armed.add(fd)
            return []
        batch, self.pending = self.pending[:count], self.pending[count:]
        return batch

    def notify(self, path, flags):
        for fd in self.armed:
            if os.path.samestat(os.fstat(fd), path.stat()):
                self.pending.append(SimpleNamespace(ident=fd, fflags=flags))

    def close(self):
        self.closed = True


class BoardCoverageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "root"
        self.other = self.root / "unrelated"
        self.other.mkdir(parents=True)
        self.tree = self.root / "subtree"
        self.populate(self.tree)

    @staticmethod
    def populate(tree):
        (tree / "nested").mkdir(parents=True)
        (tree / "nested" / "leaf").write_bytes(b"initial")

    @contextmanager
    def queue(self, limit=5):
        queue = _Queue(limit)
        with binding.HostWatchBindingGapTests().kqueue_api(),\
                patch.object(select, "kqueue", create=True, return_value=queue),\
                patch.object(os, "open", queue.acquire), patch.object(os, "close", queue.release):
            try:
                yield queue
            finally:
                self.assertTrue(queue.closed)
                self.assertFalse(queue.live or queue.armed)

    def exact(self, watch, queue):
        self.assertEqual({self.root, *self.root.rglob("*")}, set(watch._descriptors))
        self.assertEqual(set(watch._descriptors.values()), queue.armed)
        for path, fd in watch._descriptors.items():
            self.assertTrue(os.path.samestat(os.fstat(fd), path.lstat()))

    @contextmanager
    def watched(self):
        watch = tui._KqueueBoardFilesystemWakeup(self.root)
        try:
            yield watch
        finally:
            watch.close()

    def test_populated_rename_uses_only_steady_budget(self):
        with self.queue() as queue, self.watched() as watch:
            self.exact(watch, queue)
            other = watch._descriptors[self.other]
            tree = self.tree
            for name in ("new", "again", "subtree"):
                tree = tree.rename(self.root / name)
                queue.notify(tree, select.KQ_NOTE_RENAME)
                queue.notify(self.root, select.KQ_NOTE_WRITE)
                try:
                    changed = watch.drain()
                except tui.ProtocolRefusal as exc:
                    self.fail(f"steady budget refused rename: {exc.code}")
                self.assertTrue(changed)
                self.assertEqual(5, queue.peak)
                self.exact(watch, queue)
                self.assertEqual(other, watch._descriptors[self.other])
                self.assertFalse(watch.drain())
                leaf = tree / "nested" / "leaf"
                leaf.write_bytes(b"change")
                queue.notify(leaf, select.KQ_NOTE_WRITE)
                self.assertTrue(watch.drain(), "descendant-only wake")

    def test_same_names_new_vnodes_without_self_event(self):
        with self.queue() as queue, self.watched() as watch:
            parked = self.tree.rename(self.base / "parked")
            self.populate(self.tree)
            queue.notify(self.root, select.KQ_NOTE_WRITE)
            try:
                changed = watch.drain()
            except tui.ProtocolRefusal as exc:
                self.fail(f"steady budget refused replacement: {exc.code}")
            self.assertTrue(changed)
            self.exact(watch, queue)
            queue.notify(parked / "nested" / "leaf", select.KQ_NOTE_WRITE)
            self.assertFalse(watch.drain())
            queue.notify(self.tree / "nested" / "leaf", select.KQ_NOTE_WRITE)
            self.assertTrue(watch.drain())

    def test_insufficient_budget_and_registration_error_close_all(self):
        with self.queue(4) as queue:
            with self.assertRaises(tui.ProtocolRefusal) as caught, self.watched():
                self.fail("insufficient budget accepted")
            self.assertEqual(errno.EMFILE, caught.exception.__cause__.errno)
            self.assertEqual(4, queue.peak)

        def fail(fd):
            if os.path.samestat(os.fstat(fd), self.tree.stat()):
                raise FileNotFoundError(errno.ENOENT, "registration failed")

        with self.queue() as queue:
            queue.register = fail
            with self.assertRaises(tui.ProtocolRefusal) as caught, self.watched():
                self.fail("registration failure ignored")
            self.assertEqual("board_event_watch_unavailable", caught.exception.code)

    def test_disappearance_during_arm_keeps_surviving_watches(self):
        def vanish(fd):
            if self.tree.exists() and os.path.samestat(os.fstat(fd), self.tree.stat()):
                self.tree.rename(self.base / "parked")

        with self.queue() as queue:
            queue.register = vanish
            with self.watched() as watch:
                self.assertFalse(self.tree.exists())
                self.exact(watch, queue)
                queue.notify(self.other, select.KQ_NOTE_WRITE)
                self.assertTrue(watch.drain())

    def test_insertion_before_first_descent_needs_no_other_event(self):
        late = self.other / "late"

        def insert(fd):
            if os.path.samestat(os.fstat(fd), self.other.stat()):
                late.write_bytes(b"initial")

        with self.queue(6) as queue:
            queue.register = insert
            with self.watched() as watch:
                self.assertIn(late, watch._descriptors)
                self.exact(watch, queue)
                self.assertFalse(queue.pending)
                late.write_bytes(b"ready")
                queue.notify(late, select.KQ_NOTE_WRITE)
                self.assertTrue(watch.drain())

    def native(self):
        watch = tui.BoardFilesystemWakeup(self.root)
        self.addCleanup(watch.close)
        return watch

    def settle(self, watch):
        wait_readable(watch.fileno(), "missing ordinary wake")
        self.assertTrue(watch.drain())
        # Removing a watch can itself queue IN_IGNORED. Consume these before
        # testing whether a separate, later write wakes the board.
        for _ in range(4):
            if not select.select([watch.fileno()], [], [], 0)[0]:
                return
            watch.drain()
        self.fail("ordinary watch never settled")

    def test_native_in_tree_rename_preserves_live_descendants(self):
        watch = self.native()
        watches = getattr(watch._backend, "_watches", None)
        for name in ("first", "second", "third"):
            prior = set(watches.values()) if watches is not None else None
            self.tree = self.tree.rename(self.root / name)
            self.settle(watch)
            if watches is not None:
                self.assertEqual(prior, set(watches.values()))
            (self.tree / "nested" / "leaf").write_bytes(b"later")
            self.settle(watch)
        (self.other / "new").touch()
        self.settle(watch)

    def check_displacement(self, intervening_drain):
        watch = self.native()
        parked = []
        for index in range(3):
            parked.append(self.tree.rename(self.base / str(index)))
            if intervening_drain:
                self.settle(watch)
            self.populate(self.tree)
            self.settle(watch)
            for old in parked:
                (old / "nested" / "leaf").write_bytes(b"outside")
                self.assertFalse(select.select([watch.fileno()], [], [], 0)[0], "parked write woke board")
            (self.tree / "nested" / "leaf").write_bytes(b"current")
            self.settle(watch)

    def test_native_parked_after_move_drain_is_quiet(self):
        self.check_displacement(True)

    def test_native_parked_after_same_name_replacement_is_quiet(self):
        self.check_displacement(False)


class StopViewportTests(unittest.TestCase):
    def test_physical_wrap_and_return_to_wide(self):
        ordinary = rendering.TuiRenderTests().model()
        command = "floati cross disable --root /synthetic/fixture"
        model = replace(ordinary, cross_stop=(stop._UNKNOWN, stop.PLAIN, command))
        for width, height, expected in (
            (160, 48, command), (8, 9, None), (19, 9, stop.SHORT), (20, 9, stop.SHORT),
            (21, 9, stop.SHORT), (8, 1, None), (19, 2, None), (20, 3, None),
            (40, 6, None), (40, 7, stop.SHORT), (40, 8, stop.COMPACT),
            (40, 9, stop.COMPACT), (40, 10, stop.PLAIN), (160, 48, command),
        ):
            with self.subTest(width=width, height=height):
                def frame(record):
                    return tui_render.render_frame(record, width, height, selected=0, color=False)

                value = frame(model)
                # One-cell fixture glyphs, including the panel borders. A soft
                # wrap consumes a physical row without inserting a word break.
                physical = []
                for line in value.splitlines():
                    physical.extend(line[i:i + width] for i in range(0, max(1, len(line)), width))
                visible = " ".join("".join(physical[-height:]).replace("│", " ").split())
                if expected is None:
                    self.assertEqual(frame(ordinary), value, "partial stop block")
                else:
                    self.assertIn(expected, visible)
                self.assertEqual(frame(ordinary).splitlines()[-1], value.splitlines()[-1])
        self.assertIn(command, tui_render.render_plain_dump(model).splitlines())
