"""Ordinary registration must release displaced siblings before adding descendants."""
from contextlib import ExitStack
import errno
import os
from pathlib import Path
import select
import unittest
from unittest.mock import patch

from floati import tui
from tests import test_board_coverage as coverage


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.f = coverage.BoardCoverageTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def displace(self, *, reverse=False, spare=0, populated=False, replace=False):
        f = self.f
        source, survivor = f.tree, f.other
        if reverse:
            # Exchange roles without sorting or replacing the filesystem walk.
            (source / "nested").rename(survivor / "nested")
            source, survivor = survivor, source
        if populated:
            (source / "nested").rename(f.base / "away")
        staged, parked = f.base / "staged", f.base / "parked"
        f.populate(staged)
        fresh = source if replace else survivor / "fresh"
        steady = 6 if populated else 5
        walk = tui._board_watch_paths
        visits, generations, boundary = [], {}, {}
        opens = 0

        def registered(fd):
            nonlocal opens
            opens += 1
            generations[fd] = opens

        def generation(path):
            named = path.lstat()
            matches = [fd for fd in queue.armed if os.path.samestat(named, os.fstat(fd))]
            self.assertEqual(len(matches), 1, "parent not armed")
            return generations[matches[0]]

        def acquire(path, *args, **kwargs):
            if path != f.root:
                generation(path.parent)  # A watch on a parked parent cannot cover this child.
            return queue.acquire(path, *args, **kwargs)

        def schedule(*args, **kwargs):
            for path in walk(*args, **kwargs):
                visits.append(path)
                yield path
                if len(visits) == len(top):
                    self.assertEqual(visits[0], f.root)
                    self.assertEqual(set(visits), top)
                    boundary.update((p, generation(p)) for p in top)
                    source.rename(parked)
                    staged.rename(fresh)
                    queue.notify(f.root, select.KQ_NOTE_WRITE)
                    self.assertEqual(len(queue.pending), 1)

        with f.queue(steady + spare) as queue, ExitStack() as stack:
            queue.register = registered
            if populated:
                watch = stack.enter_context(f.watched())
                (f.root / "added").mkdir()
                queue.notify(f.root, select.KQ_NOTE_WRITE)
            top = {f.root, *f.root.iterdir()}
            with patch.object(tui, "_board_watch_paths", schedule), patch.object(os, "open", acquire):
                try:
                    if populated:
                        self.assertTrue(watch.drain())
                    else:
                        watch = stack.enter_context(f.watched())
                except tui.ProtocolRefusal as exc:
                    self.fail(f"displaced sibling refused: {exc.code}")
            self.assertTrue(boundary)
            self.assertEqual(queue.peak, steady, "excess sibling watches")
            self.assertTrue(watch.coverage_lost)
            f.exact(watch, queue)
            for path in top - {source}:
                self.assertEqual(boundary[path], generation(path))
            self.assertNotIn(boundary[source], [generations[fd] for fd in queue.armed])
            self.assertTrue(watch.drain(), "lost pending notification")
            self.assertFalse(watch.drain())
            if populated:
                queue.notify(parked, select.KQ_NOTE_ATTRIB)
            else:
                old = parked / "nested" / "leaf"
                old.write_bytes(b"parked")
                queue.notify(old, select.KQ_NOTE_WRITE)
            self.assertFalse(watch.drain())
            leaf = fresh / "nested" / "leaf"
            leaf.write_bytes(b"later")
            queue.notify(leaf, select.KQ_NOTE_WRITE)
            self.assertTrue(watch.drain(), "fresh leaf did not wake")
            self.assertFalse(watch.drain())
            f.exact(watch, queue)

    def test_distinct_subtree(self):
        self.displace()

    def test_exchanged_siblings(self):
        self.displace(reverse=True)

    def test_spare_budget_exposes_peak(self):
        self.displace(spare=3)

    def test_replaced_parent_is_armed_before_child(self):
        self.displace(replace=True)

    def test_new_sibling_on_populated_watch(self):
        self.displace(populated=True)

    def test_genuine_growth_does_not_retry(self):
        f = self.f
        (f.other / "extra").touch()
        with f.queue() as queue, patch.object(os, "open", wraps=queue.acquire) as opening:
            with self.assertRaises(tui.ProtocolRefusal) as caught, f.watched():
                self.fail("accepted real growth")
            self.assertEqual(caught.exception.code, "board_event_watch_unavailable")
            self.assertEqual(caught.exception.__cause__.errno, errno.EMFILE)
            self.assertEqual(opening.call_count, 6, "retried genuine exhaustion")

    def test_wide_and_deep_registration_checks_siblings_in_batches(self):
        f = self.f
        parent = f.other
        for index in range(32):
            (f.root / str(index)).mkdir()
            parent = parent / "next"
            parent.mkdir()
        lookups = []
        lstat = Path.lstat

        def count(path):
            if path == f.tree:
                lookups.append(path)
            return lstat(path)

        with f.queue(69) as queue, patch.object(Path, "lstat", count), f.watched() as watch:
            self.assertLessEqual(len(lookups), 8, "repeated sibling scans")
            f.exact(watch, queue)
