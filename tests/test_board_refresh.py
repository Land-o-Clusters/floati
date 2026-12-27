"""An invalidated watch can free a slot before ordinary refresh begins."""
import errno
import os
import select
import unittest
from unittest.mock import patch

from floati import tui
from tests import test_board_coverage as coverage


class RefreshTests(unittest.TestCase):
    def setUp(self):
        f = self.f = coverage.BoardCoverageTests()
        self.addCleanup(f.doCleanups)
        f.setUp()

    def pressure(self, *, invalidate, spare=0, multiple=False, pending=False):
        f = self.f
        staged, parked = f.base / "staged", f.base / "parked"
        f.populate(staged)
        renamed = {f.other: f.root / "first"}
        if multiple:
            (f.root / "stable").mkdir()
            sibling = f.root / "sibling"
            sibling.mkdir()
            renamed[sibling] = f.root / "second"
        steady = len({f.root, *f.root.rglob("*")})
        children = set(f.root.iterdir())
        original = {p: p.stat() for p in children}
        fresh = renamed[f.other] / "fresh"
        walk = tui._board_watch_paths
        visits, generations, boundary = [], {}, {}
        opened = []

        def registered(fd):
            opened.append(fd)
            generations[fd] = len(opened)

        def identities():
            f.exact(watch, queue)
            self.assertEqual(steady, len(queue.live))
            return {p: generations[fd] for p, fd in watch._descriptors.items()}

        def schedule(*args, **kwargs):
            for path in walk(*args, **kwargs):
                visits.append(path)
                yield path
                # Resumption means the watcher consumed this yield. Move once,
                # after both siblings (and any controls) but before descent.
                if len(visits) == 1 + len(children):
                    self.assertEqual(visits[0], f.root)
                    self.assertEqual(set(visits[1:]), (children - renamed.keys()) | set(renamed.values()))
                    boundary.update(identities())
                    for p in children:
                        self.assertTrue(os.path.samestat(original[p], renamed.get(p, p).stat()))
                    self.assertEqual(before[f.tree], boundary[f.tree])
                    for target in renamed.values():
                        self.assertGreater(boundary[target], steady)
                    f.tree.rename(parked)
                    staged.rename(fresh)
                    if pending:
                        queue.notify(f.root, select.KQ_NOTE_WRITE)

        with f.queue(steady + spare) as queue:
            queue.register = registered
            with f.watched() as watch:
                before = identities()
                for old, new in renamed.items():
                    old.rename(new)
                    if invalidate:
                        queue.notify(new, select.KQ_NOTE_RENAME)
                queue.notify(f.root, select.KQ_NOTE_WRITE)
                self.assertEqual(1 + (len(renamed) if invalidate else 0), len(queue.pending))
                with patch.object(tui, "_board_watch_paths", schedule):
                    try:
                        self.assertTrue(watch.drain())
                    except tui.ProtocolRefusal as exc:
                        self.fail(f"steady tree refused after displacement: {exc.code}")
                self.assertTrue(boundary)
                self.assertEqual(steady, queue.peak, "excess watchers during displacement")
                self.assertTrue(watch.coverage_lost)
                after = identities()
                for p in {f.root, *children} - {f.tree}:
                    target = renamed.get(p, p)
                    self.assertEqual(boundary[target], after[target])
                    if p == target:
                        self.assertEqual(before[p], after[p])
                for p in (f.tree, f.tree / "nested", f.tree / "nested" / "leaf"):
                    self.assertNotIn(before[p], after.values())
                self.assertEqual(pending, watch.drain(), "pending parent notification")
                self.assertFalse(watch.drain())
                for tree, live in ((parked, False), (fresh, True)):
                    leaf = tree / "nested" / "leaf"
                    leaf.write_bytes(b"later")
                    queue.notify(leaf, select.KQ_NOTE_WRITE)
                    self.assertEqual(live, watch.drain(), "leaf-only wake")
                    self.assertFalse(watch.drain())
                self.assertEqual(after, identities())

    def test_parent_notification_alone(self):
        self.pressure(invalidate=False)

    def test_rename_notification_at_steady_budget(self):
        self.pressure(invalidate=True)

    def test_spare_slots_do_not_mask_transient_peak(self):
        self.pressure(invalidate=True, spare=3)

    def test_multiple_invalidations_and_pending_parent(self):
        self.pressure(invalidate=True, multiple=True, pending=True)

    def test_real_growth_after_invalidation_refuses_once(self):
        f = self.f
        with f.queue() as queue, f.watched() as watch:
            first = f.other.rename(f.root / "first")
            queue.notify(first, select.KQ_NOTE_RENAME)
            (first / "added").write_bytes(b"new")
            with patch.object(os, "open", wraps=queue.acquire) as opening:
                with self.assertRaises(tui.ProtocolRefusal) as error:
                    watch.drain()
            self.assertEqual("board_event_watch_unavailable", error.exception.code)
            self.assertEqual(errno.EMFILE, error.exception.__cause__.errno)
            self.assertEqual(2, opening.call_count, "retry after genuine exhaustion")
            self.assertTrue(watch.coverage_lost)
