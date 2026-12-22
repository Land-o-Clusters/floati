"""An ENOENT after selecting an existing input parent loses watch coverage.

Private deterministic backend fixtures bind real owned directory descriptors.
Only native registration or its first open is faulted; no hook/process runs.
The parent owns RED/GREEN execution.
"""
from contextlib import nullcontext
import errno
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

import tests
from floati import tui
from floati.errors import ProtocolRefusal
from tests.temp_roots import REAL_TEMP_ROOT


class HostWatchBindingGapTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=REAL_TEMP_ROOT)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.parent = self.root / "state" / "host-observations" / "selected-seat"
        self.parent.mkdir(parents=True)
        self.target = self.parent / "latest.json"

    def selected_open(self, failed, *, inject):
        native_open = tui._open_selected_watch_path
        def open_path(root, path):
            if inject and path == self.parent and not failed:
                self.assertTrue(path.is_dir(), "control must fault an already selected existing parent")
                failed.append("open")
                raise FileNotFoundError(errno.ENOENT, "fixture selected-parent binding gap")
            return native_open(root, path)
        return open_path

    def assert_rebound_is_not_complete_coverage(self, backend, failed, mapping):
        proxy = tui.BoardFilesystemWakeup.__new__(tui.BoardFilesystemWakeup)
        proxy._backend = backend
        try:
            backend._refresh()
        except (ProtocolRefusal, OSError) as refusal:
            self.assertTrue(failed, "refusal preceded the controlled acquisition gap")
            if isinstance(refusal, ProtocolRefusal):
                self.assertEqual("board_event_watch_unavailable", refusal.code)
            return  # Refusing acquisition also prevents a due publisher starting.
        self.assertTrue(failed, "first selected binding was never faulted")
        backend._refresh()  # The path/registration has recovered, without a new source.
        self.assertIn(self.parent, mapping, "control did not restore the missing parent watch")
        self.assertTrue(proxy.coverage_lost,
            "later ancestor/parent registration silently erased a real initial coverage gap")

    def kqueue_fixture(self):
        backend = tui._KqueueBoardFilesystemWakeup.__new__(tui._KqueueBoardFilesystemWakeup)
        backend._root, backend._paths = self.root, (self.target,)
        backend._descriptors, backend._observer_snapshots = {}, {}
        backend._closed, backend.coverage_lost = False, False
        backend._queue = SimpleNamespace(control=lambda *_args: [], close=lambda: None)
        self.addCleanup(backend.close)
        return backend

    def kqueue_api(self):
        # Permit the same deterministic registration control on Linux and macOS.
        return mock.patch.multiple(tui.select, create=True,
            KQ_NOTE_WRITE=1, KQ_NOTE_EXTEND=2, KQ_NOTE_ATTRIB=4, KQ_NOTE_LINK=8,
            KQ_NOTE_RENAME=16, KQ_NOTE_DELETE=32, KQ_NOTE_REVOKE=64,
            KQ_FILTER_VNODE=-4, KQ_EV_ADD=1, KQ_EV_CLEAR=32, KQ_EV_ERROR=64,
            kevent=lambda *args, **kwargs: SimpleNamespace(args=args, **kwargs))

    def replace_during_stat(self, replacements, *, continuous=False):
        native_stat = os.stat
        def replace(path, **kwargs):
            if path == self.target.name and "dir_fd" in kwargs and (continuous or not replacements):
                self.assertFalse(kwargs["follow_symlinks"])
                self.assertLess(len(replacements), 3)
                new = self.parent / "incoming"
                new.write_text("new")
                os.replace(new, self.target)
                replacements.append(self.target.stat().st_ino)
            return native_stat(path, **kwargs)
        return mock.patch.object(os, "stat", replace)

    def assert_bound(self, backend):
        self.assertFalse(backend.coverage_lost)
        self.assertTrue(os.path.samestat(self.target.stat(), os.fstat(backend._descriptors[self.target])))

    def test_selected_replacement_between_open_and_stat_rearms_and_reports_change(self):
        self.target.write_text("original")
        backend, replacements = self.kqueue_fixture(), []
        with self.kqueue_api():
            backend._refresh()
            with self.replace_during_stat(replacements):
                self.assertTrue(backend.drain())
            self.assertEqual([self.target.stat().st_ino], replacements)
            self.assert_bound(backend)
            self.assertFalse(backend.drain())

    def test_continuous_replacement_is_bounded_then_next_event_rearms(self):
        self.target.touch()
        backend, replacements = self.kqueue_fixture(), []
        with self.kqueue_api():
            backend._refresh()
            with self.replace_during_stat(replacements, continuous=True):
                self.assertTrue(backend.drain())
            self.assertEqual(3, len(replacements))
            self.assertFalse(backend.coverage_lost)
            self.assertNotIn(self.target, backend._descriptors)
            parent = backend._descriptors[self.parent]
            backend._queue.control = lambda changes, *_: [] if changes else [
                SimpleNamespace(ident=parent, fflags=tui.select.KQ_NOTE_WRITE)]
            backend.drain()
            self.assert_bound(backend)

    def test_selected_delete_notification_requires_a_real_replacement(self):
        for replace in (True, False):
            with self.subTest(replace=replace), self.kqueue_api():
                self.target.touch()
                backend = self.kqueue_fixture()
                backend._refresh()
                old = backend._descriptors[self.target]
                backend._queue.control = lambda changes, *_: [] if changes else [
                    SimpleNamespace(ident=old, fflags=tui.select.KQ_NOTE_DELETE)]
                if replace:
                    new = self.parent / "next"
                    new.touch()
                    os.replace(new, self.target)
                else:
                    self.target.unlink()
                self.assertTrue(backend.drain())
                if replace:
                    self.assert_bound(backend)
                else:
                    self.assertTrue(backend.coverage_lost)

    def test_selected_file_rejects_unsafe_successors(self):
        for kind in ("symlink", "directory", "fifo", "wrong-owner"):
            with self.subTest(kind=kind), self.kqueue_api():
                self.target.touch()
                backend = self.kqueue_fixture()
                backend._refresh()
                self.target.unlink()
                if kind == "symlink":
                    self.target.symlink_to(self.parent)
                elif kind == "directory":
                    self.target.mkdir()
                elif kind == "fifo":
                    os.mkfifo(self.target)
                else:
                    self.target.touch()
                native_fstat = os.fstat
                def owner(fd):
                    info = native_fstat(fd)
                    if kind == "wrong-owner" and os.path.samestat(info, self.target.stat()):
                        fields = list(info)
                        fields[4] = os.getuid() + 1
                        return os.stat_result(fields)
                    return info
                try:
                    with mock.patch.object(os, "fstat", owner),\
                            self.assertRaises(ProtocolRefusal) as refusal:
                        backend.drain()
                    self.assertEqual("board_event_watch_unavailable", refusal.exception.code)
                finally:
                    if kind == "directory":
                        self.target.rmdir()
                    else:
                        self.target.unlink()

    def test_selected_registration_rechecks_identity_after_arming(self):
        self.target.touch()
        backend, swapped = self.kqueue_fixture(), []
        def register(changes, *_):
            if changes and not swapped and os.path.samestat(
                    os.fstat(changes[0].args[0]), self.target.stat()):
                new = self.parent / "next"
                new.touch()
                os.replace(new, self.target)
                swapped.append(True)
            return []
        backend._queue.control = register
        with self.kqueue_api():
            backend._refresh()
        self.assertTrue(swapped)
        self.assert_bound(backend)

    def test_selected_registration_error_still_refuses_and_closes_candidate(self):
        self.target.touch()
        backend = self.kqueue_fixture()
        failed = []
        def register(changes, *_):
            if changes:
                failed.append(changes[0].args[0])
                raise FileNotFoundError(errno.ENOENT, "fixture registration failure")
            return []
        backend._queue.control = register
        with self.kqueue_api(), self.assertRaises(ProtocolRefusal) as refusal:
            backend.drain()
        self.assertEqual("board_event_watch_unavailable", refusal.exception.code)
        self.assertTrue(backend.coverage_lost)
        self.assertEqual(1, len(failed))
        with self.assertRaises(OSError):
            os.fstat(failed[0])

    def test_explicit_empty_archive_directory_cannot_be_replaced_by_a_file(self):
        archive = self.root / "archive"
        archive.mkdir()
        backend = self.kqueue_fixture()
        backend._paths = (archive,)
        backend._directories = {archive}
        with self.kqueue_api():
            backend._refresh()
            self.assertTrue(os.path.samestat(archive.stat(), os.fstat(backend._descriptors[archive])))
            archive.rmdir()
            archive.touch()
            with self.assertRaises(ProtocolRefusal) as refusal:
                backend.drain()
            self.assertEqual("board_event_watch_unavailable", refusal.exception.code)

    def test_kqueue_existing_selected_parent_open_gap_remains_sticky_after_rebind(self):
        backend, failed = self.kqueue_fixture(), []
        with self.kqueue_api(), mock.patch.object(tui, "_open_selected_watch_path",
                side_effect=self.selected_open(failed, inject=True)):
            self.assert_rebound_is_not_complete_coverage(backend, failed, backend._descriptors)

    def inotify_fixture(self, failed, *, registration_gap=False):
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        backend = tui._InotifyBoardFilesystemWakeup.__new__(tui._InotifyBoardFilesystemWakeup)
        backend._root, backend._paths = self.root, (self.target,)
        backend._watches, backend._identities = {}, {}
        backend._descriptor, backend._closed, backend.coverage_lost = reader, False, False
        parent = self.parent.stat()
        parent_identity = (parent.st_dev, parent.st_ino)
        registrations = {}
        def add_watch(_descriptor, coordinate, _mask):
            # The actual backend passes its owned selected-directory FD.
            opened = os.fstat(int(os.fsdecode(coordinate).rsplit("/", 1)[-1]))
            identity = (opened.st_dev, opened.st_ino)
            if registration_gap and identity == parent_identity and not failed:
                failed.append("registration")
                return -1
            if identity not in registrations:
                registrations[identity] = len(registrations) + 1
            return registrations[identity]
        backend._libc = SimpleNamespace(inotify_add_watch=add_watch,
            inotify_rm_watch=lambda *_args: 0)
        self.addCleanup(backend.close)
        return backend

    def test_inotify_existing_selected_parent_open_gap_remains_sticky_after_rebind(self):
        failed = []
        backend = self.inotify_fixture(failed)
        with mock.patch.object(tui, "_open_selected_watch_path",
                side_effect=self.selected_open(failed, inject=True)):
            self.assert_rebound_is_not_complete_coverage(backend, failed, backend._watches)

    def test_inotify_selected_parent_registration_enoent_remains_sticky_after_rebind(self):
        failed = []
        backend = self.inotify_fixture(failed, registration_gap=True)
        with mock.patch.object(tui.ctypes, "get_errno", return_value=errno.ENOENT):
            self.assert_rebound_is_not_complete_coverage(backend, failed, backend._watches)

    def test_absent_future_input_with_fully_bound_existing_parents_is_not_coverage_loss(self):
        self.assertFalse(self.target.exists())
        kqueue = self.kqueue_fixture()
        with self.kqueue_api():
            kqueue._refresh()
            self.assertIn(self.parent, kqueue._descriptors)
            self.assertFalse(kqueue.coverage_lost)
        inotify = self.inotify_fixture([])
        inotify._refresh()
        self.assertIn(self.parent, inotify._watches)
        self.assertFalse(inotify.coverage_lost)

    def test_board_drain_loses_coverage_on_observer_stat_io_error(self):
        queue = SimpleNamespace(control=lambda *_: [], close=lambda: None)
        native_scan = os.scandir
        failure = OSError(errno.EIO, "fixture observer read error")
        entry = SimpleNamespace(name=self.target.name, stat=mock.Mock(side_effect=failure))
        def scan(path):
            return nullcontext([entry]) if path == self.parent else native_scan(path)

        with self.kqueue_api(), mock.patch.object(tui.select, "kqueue", create=True, return_value=queue):
            source = tui.BoardFilesystemWakeup(self.root)
            self.addCleanup(source.close)
            self.assertFalse(source.coverage_lost)
            with mock.patch.object(os, "scandir", scan), self.assertRaises(OSError) as raised:
                source.drain()
            self.assertIs(failure, raised.exception)
            entry.stat.assert_called_once_with(follow_symlinks=False)
            self.assertTrue(source.coverage_lost)
            source.drain()
            self.assertTrue(source.coverage_lost)

    def test_selected_identity_retries_only_two_owned_regular_files(self):
        uid = os.getuid()
        def info(inode, mode=stat.S_IFREG, owner=uid):
            return os.stat_result((mode, inode, 1, 1, owner, 0, 0, 0, 0, 0))

        opened = info(1)
        self.assertIsNone(tui._check_selected_identity(opened, info(1)))
        with self.assertRaises(tui._SelectedFileReplaced):
            tui._check_selected_identity(opened, info(2))
        for before, after in (
                (opened, info(2, owner=uid + 1)),
                (info(1, owner=uid + 1), info(2)),
                (info(1, owner=uid + 1), info(2, owner=uid + 1)),
                (opened, info(2, stat.S_IFLNK)),
                (opened, info(2, stat.S_IFIFO)),
                (opened, info(2, stat.S_IFDIR))):
            with self.subTest(before=before, after=after):
                with self.assertRaises(OSError) as raised:
                    tui._check_selected_identity(before, after)
                self.assertIs(type(raised.exception), OSError)
                self.assertEqual(errno.ESTALE, raised.exception.errno)

    def test_selected_binding_checks_candidate_owner_before_reusing_same_inode(self):
        self.target.touch()
        backend = self.kqueue_fixture()
        with self.kqueue_api():
            backend._refresh()
            current = backend._descriptors[self.target]
            candidate = tui._open_selected_watch_path(self.root, self.target)
            native_fstat = os.fstat
            fields = list(native_fstat(candidate))
            fields[stat.ST_UID] = os.getuid() + 1
            def owner(fd):
                return os.stat_result(fields) if fd == candidate else native_fstat(fd)
            with mock.patch.object(tui, "_open_selected_watch_path", return_value=candidate),\
                    mock.patch.object(os, "fstat", owner), self.assertRaises(OSError) as raised:
                backend._bind_selected(self.target, directory=False)
            self.assertEqual(errno.EPERM, raised.exception.errno)
            self.assertEqual(current, backend._descriptors[self.target])
            self.assert_bound(backend)
            with self.assertRaises(OSError) as closed:
                os.fstat(candidate)
            self.assertEqual(errno.EBADF, closed.exception.errno)

    def test_selected_binding_rechecks_owner_after_registration(self):
        self.target.touch()
        backend = self.kqueue_fixture()
        fields = list(self.target.lstat())
        fields[stat.ST_UID] = os.getuid() + 1
        with self.kqueue_api(), mock.patch.object(Path, "lstat", return_value=os.stat_result(fields)),\
                self.assertRaises(OSError) as raised:
            backend._bind_selected(self.target, directory=False)
        self.assertEqual(errno.EPERM, raised.exception.errno)
        self.assertNotIn(self.target, backend._descriptors)

    def check_unselected_prefix(self, backend, watches):
        self.target.touch()
        prefix = self.root / "state" / "alias"
        prefix.symlink_to(self.parent, target_is_directory=True)
        backend._paths = (prefix / self.target.name,)
        self.assertTrue(backend._paths[0].is_file())
        backend._refresh()
        self.assertEqual({self.root, prefix.parent}, set(watches))
        self.assertFalse(backend.coverage_lost)

    def test_kqueue_stops_at_unselected_symlink_prefix(self):
        backend = self.kqueue_fixture()
        with self.kqueue_api():
            self.check_unselected_prefix(backend, backend._descriptors)

    def test_inotify_stops_at_unselected_symlink_prefix(self):
        backend = self.inotify_fixture([])
        self.check_unselected_prefix(backend, backend._watches)
