"""Board coverage during a lazy walk and on the actual Ask surface."""
from dataclasses import replace
from io import StringIO
import errno
import os
import select
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from floati import cli, cross_stop as stop, tui
from tests import test_board_coverage as coverage, test_cross_stop_guidance as guidance
from tests import test_tui_render as rendering


class TTY(StringIO):
    def isatty(self):
        return True

    def fileno(self):
        return 91


def compose(model, root, size, events):
    frames = []
    current = []
    run = tui.run_board
    sync = tui.synchronized_output_frame

    def capture(frame, **kwargs):
        current[:] = [frame]
        return sync(frame, **kwargs)

    def read_event(timeout):
        frames.append(current[0])
        return next(events)

    def drive(**kwargs):
        kwargs.update(model_loader=lambda: model, input_stream=TTY(), output_stream=TTY(),
                      read_event=read_event, terminal_response=b"\x1b[?1;2c")
        return run(**kwargs)

    with patch.dict(os.environ, TERM="xterm", NO_COLOR="1"),\
            patch.object(tui.termios, "tcgetattr", return_value=[]),\
            patch.object(tui.termios, "tcsetattr"), patch.object(tui.tty, "setcbreak"),\
            patch.object(tui.shutil, "get_terminal_size", side_effect=lambda _: os.terminal_size(size)),\
            patch.object(tui, "synchronized_output_frame", capture), patch.object(tui, "run_board", drive):
        cli._board(SimpleNamespace(demo=False, session="fixture-session", root=str(root.path), no_animation=False))
    return frames


class WalkTests(unittest.TestCase):
    def setUp(self):
        self.f = coverage.BoardCoverageTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()

    def exercise(self, *, first=False, move=False, replace_tree=False):
        f = self.f
        walk = tui._board_watch_paths
        visits = []
        tree = f.tree
        original = tree.stat()
        with f.queue() as queue, f.watched() as watch:
            f.exact(watch, queue)
            if first:
                tree = tree.rename(f.root / "first")
            queue.notify(f.root, select.KQ_NOTE_WRITE)

            def schedule(*args, **kwargs):
                nonlocal tree
                for path in walk(*args, **kwargs):
                    visits.append(path)
                    yield path
                    if len(visits) == 3:
                        self.assertEqual(visits[0], f.root)
                        self.assertEqual(set(visits[1:]), {tree, f.other})
                        self.assertTrue(os.path.samestat(original, os.fstat(watch._descriptors[tree])))
                        if move:
                            tree = tree.rename(f.other / "moved")
                        elif replace_tree:
                            tree.rename(f.base / "parked")
                            f.populate(tree)

            with patch.object(tui, "_board_watch_paths", schedule):
                try:
                    self.assertTrue(watch.drain())
                except tui.ProtocolRefusal as exc:
                    self.fail(f"five steady entries refused during traversal: {exc.code}")
            self.assertGreater(len(visits), 3)
            self.assertEqual(5, queue.peak)
            self.assertEqual(not replace_tree, os.path.samestat(original, tree.stat()))
            f.exact(watch, queue)
            self.assertFalse(watch.drain())
            if replace_tree:
                queue.notify(f.base / "parked", select.KQ_NOTE_WRITE)
                self.assertFalse(watch.drain())
            leaf = tree / "nested" / "leaf"
            leaf.write_bytes(b"later")
            queue.notify(leaf, select.KQ_NOTE_WRITE)
            self.assertTrue(watch.drain(), "later leaf-only wake")
            f.exact(watch, queue)

    def test_unchanged(self):
        self.exercise()

    def test_move_before_drain(self):
        self.exercise(first=True)

    def test_move_after_both_visits(self):
        self.exercise(move=True)

    def test_move_during_initial_registration(self):
        f = self.f
        walk = tui._board_watch_paths
        visits = []
        moved = f.other / "moved"

        def schedule(*args, **kwargs):
            for path in walk(*args, **kwargs):
                visits.append(path)
                yield path
                if len(visits) == 3:
                    self.assertEqual(set(visits), {f.root, f.other, f.tree})
                    self.assertEqual(3, len(queue.armed))
                    f.tree.rename(moved)

        with f.queue() as queue, patch.object(tui, "_board_watch_paths", schedule):
            try:
                with f.watched() as watch:
                    f.exact(watch, queue)
                    self.assertEqual(5, queue.peak)
                    self.assertFalse(watch.drain())
                    leaf = moved / "nested" / "leaf"
                    leaf.write_bytes(b"later")
                    queue.notify(leaf, select.KQ_NOTE_WRITE)
                    self.assertTrue(watch.drain())
            except tui.ProtocolRefusal as exc:
                self.fail(f"initial traversal refused at steady budget: {exc.code}")

    def test_move_after_first_newcomer(self):
        self.exercise(first=True, move=True)

    def test_replace_visited_directory_at_same_name(self):
        self.exercise(replace_tree=True)

    def test_same_name_replacement_after_first_newcomer(self):
        self.exercise(first=True, replace_tree=True)

    def test_visited_subtree_disappears_before_descent(self):
        f = self.f
        walk = tui._board_watch_paths
        visits = []

        def vanish(*args, **kwargs):
            for path in walk(*args, **kwargs):
                visits.append(path)
                yield path
                if len(visits) == 3:
                    f.tree.rename(f.base / "parked")

        with f.queue() as queue, f.watched() as watch:
            queue.notify(f.root, select.KQ_NOTE_WRITE)
            with patch.object(tui, "_board_watch_paths", vanish):
                self.assertTrue(watch.drain())
            f.exact(watch, queue)
            queue.notify(f.base / "parked", select.KQ_NOTE_WRITE)
            self.assertFalse(watch.drain())

    def test_continual_replacement_stops_and_closes(self):
        f = self.f
        walk = tui._board_watch_paths
        changes = []

        def churn(*args, **kwargs):
            for index, path in enumerate(walk(*args, **kwargs)):
                yield path
                if index == 2:
                    self.assertLess(len(changes), 3, "unbounded restart")
                    changes.append(f.tree.rename(f.base / str(len(changes))))
                    f.populate(f.tree)

        with f.queue() as queue, f.watched() as watch:
            queue.notify(f.root, select.KQ_NOTE_WRITE)
            with patch.object(tui, "_board_watch_paths", churn), self.assertRaises(tui.ProtocolRefusal):
                watch.drain()
            self.assertTrue(changes)
            self.assertEqual(5, queue.peak)

    def test_many_additions_keep_unrelated_inspections_bounded(self):
        f = self.f
        with f.queue(45) as queue, f.watched() as watch:
            for index in range(40):
                (f.tree / str(index)).write_bytes(b"new")
            queue.notify(f.tree, select.KQ_NOTE_WRITE)
            original = os.fstat
            unrelated = watch._descriptors[f.other]
            visits = []

            def count(fd):
                if fd == unrelated:
                    visits.append(fd)
                return original(fd)

            with patch.object(os, "fstat", count):
                self.assertTrue(watch.drain())
            f.exact(watch, queue)
            self.assertLessEqual(len(visits), 6, "repeated full scans for new children")

    def test_real_growth_refuses_with_no_displaced_slot(self):
        f = self.f
        with f.queue() as queue, f.watched() as watch:
            (f.other / "new").write_bytes(b"new")
            queue.notify(f.other, select.KQ_NOTE_WRITE)
            with self.assertRaises(tui.ProtocolRefusal) as caught:
                watch.drain()
            self.assertEqual("board_event_watch_unavailable", caught.exception.code)
            self.assertEqual(errno.EMFILE, caught.exception.__cause__.errno)
            self.assertEqual(5, queue.peak)


class AskTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture = guidance.GuidanceTests()
        cls.addClassCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.held()
        cls.root = fixture.root
        cls.ordinary = rendering.TuiRenderTests().model()
        cls.pending = replace(cls.ordinary, cross_stop=tui.model_from_root(cls.root).cross_stop)

    def visible(self, frame, width, height):
        cells = []
        for line in frame.splitlines():
            cells.extend(line[i:i + width] for i in range(0, max(1, len(line)), width))
        return " ".join("".join(cells[-height:]).replace("│", " ").split())

    def test_open_resize_and_cancel(self):
        self.assertIn(stop._UNFINISHED, self.pending.cross_stop)
        size = [40, 12]
        full = stop._UNKNOWN + " " + stop.PLAIN
        cases = [(40, 12, stop.COMPACT), (40, 13, full), (40, 11, stop.COMPACT),
                 (40, 10, stop.SHORT), (40, 9, None), (38, 10, stop.SHORT),
                 (37, 10, None), (19, 12, stop.SHORT), (20, 12, stop.SHORT),
                 (8, 9, None), (8, 13, None), (180, 55, stop._UNFINISHED),
                 (40, 12, stop.COMPACT)]

        def events():
            yield "?"
            for width, height, _ in cases[1:]:
                size[:] = [width, height]
                yield tui.BoardResizeEvent()
            yield "\x07"
            yield "q"

        closed, *opened, cancelled = compose(self.pending, self.root, size, events())
        before, *ordinary, after = compose(self.ordinary, self.root, size, events())
        self.assertEqual(closed, cancelled)
        self.assertEqual(before, after)
        self.assertIn("? ask", closed)
        self.assertIn("Ctrl-G cancel", opened[0])
        self.assertEqual(len(cases), len(opened))
        for (w, h, message), frame, control in zip(cases, opened, ordinary):
            with self.subTest(width=w, height=h):
                self.assertEqual(frame.splitlines()[0], control.splitlines()[0])
                self.assertEqual(frame.splitlines()[-4:], control.splitlines()[-4:])
                if message is None:
                    self.assertEqual(frame, control, "clipped stop")
                else:
                    text = self.visible(frame, w, h)
                    self.assertIn(message, text)
                    if w == 180:
                        for line in self.pending.cross_stop:
                            self.assertIn(line, text)

    def test_draft_wrap_changes_board_space(self):
        frames = compose(self.pending, self.root, [40, 13], iter(["?", *("x" * 41), "\x7f", "\x07", "q"]))
        self.assertEqual(frames[0], frames[-1])
        self.assertEqual(["x" * 40, "x"], frames[-3].splitlines()[-3:-1])
        self.assertIn(stop.PLAIN, self.visible(frames[-4], 40, 13))
        self.assertIn(stop.COMPACT, self.visible(frames[-3], 40, 13))
        self.assertIn(stop.PLAIN, self.visible(frames[-2], 40, 13))
