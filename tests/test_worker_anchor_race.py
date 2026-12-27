"""Force a competing creator between the anchor lookup and mkdir."""
import errno
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from floati import fixture_ids, worker_launch_anchors
from floati.workers import WorkerRunner
from tests import test_workers as fixture


class WorkerAnchorRaceTests(unittest.TestCase):
    setUp = fixture.WorkerContractTests.setUp

    def launch(self, kind):
        fixture.WorkerContractTests.grant(self)
        self.identity = Path(self.temp.name) / 'identity'
        anchor = self.root.tenant_home / 'state/worker-runner-anchors'
        if kind == 'existing':
            anchor.mkdir(mode=0o700, parents=True)
            anchor.chmod(0o755)
        mkdir, fstat = os.mkdir, os.fstat
        collisions = []
        foreign = []

        def compete(name, mode=0o777, *, dir_fd=None):
            if name != anchor.name or dir_fd is None:
                return mkdir(name, mode, dir_fd=dir_fd)
            if kind == 'file':
                anchor.touch()
            elif kind == 'symlink':
                target = self.identity.parent / 'outside'
                target.mkdir(mode=0o700)
                anchor.symlink_to(target)
            else:
                mkdir(name, 0o700, dir_fd=dir_fd)
                if kind == 'mode':
                    anchor.chmod(0o755)
                if kind == 'owner':
                    foreign.append(anchor.stat())
            try:
                return mkdir(name, mode, dir_fd=dir_fd)
            except FileExistsError as exc:
                collisions.append(exc.errno)
                raise

        def metadata(fd):
            info = fstat(fd)
            if foreign and os.path.samestat(info, foreign[0]):
                fields = list(info)
                fields[4] = info.st_uid + 1
                return os.stat_result(fields)
            return info

        runner = WorkerRunner(self.root, {'fixture': fixture._RuntimeIdentityAdapter(self.identity)})
        with patch.object(worker_launch_anchors.os, 'mkdir', compete), patch.object(
                worker_launch_anchors.os, 'fstat', metadata):
            result = runner.run(fixture_ids.builder('a'), 'fixture', now=fixture.NOW)
        self.assertEqual([] if kind == 'existing' else [errno.EEXIST], collisions)
        return result

    def test_concurrent_creator_allows_launch(self):
        result = self.launch('directory')
        self.assertEqual('complete', result['transition'], result['outcome_code'])
        self.assertTrue(self.identity.is_file())

    def assert_refused(self, kind):
        result = self.launch(kind)
        self.assertEqual('degrade', result['transition'])
        self.assertEqual('process_start_failed', result['outcome_code'])
        self.assertFalse(self.identity.exists())

    def test_symlink_refused(self):
        self.assert_refused('symlink')

    def test_file_refused(self):
        self.assert_refused('file')

    def test_foreign_owner_refused(self):
        self.assert_refused('owner')

    def test_wrong_mode_refused(self):
        self.assert_refused('mode')

    def test_preexisting_wrong_mode_refused_without_collision(self):
        self.assert_refused('existing')
