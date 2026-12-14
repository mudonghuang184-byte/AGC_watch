"""Evidence boundaries, using synthetic JPEGs and temporary directories only."""

import builtins
import ctypes
import io
import os
import stat
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np

from agc_watch.evidence import (EvidenceError, checked_dir, checked_shot, save_snapshot,
                                validate_dirs)


class EvidenceGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.events = self.root / 'events'
        self.logs = self.root / 'logs'
        self.events.mkdir()
        self.logs.mkdir()
        self.frame = np.full((40, 80, 3), 32, np.uint8)
        ok, jpg = cv2.imencode('.jpg', self.frame)
        self.assertTrue(ok)
        self.jpeg = jpg.tobytes()
        self.old = self.events / '20200101_000000_t1.jpg'
        self.old.write_bytes(self.jpeg)

    def test_dedicated_local_directories(self):
        validate_dirs(str(self.root), 'events', 'logs')
        self.assertEqual(Path(checked_dir('events', root=str(self.root))), self.events)
        self.assertEqual(Path(checked_dir(str(self.logs))), self.logs)

    @unittest.skipUnless(os.name == 'nt', 'Windows path parsing')
    def test_unsafe_windows_names_rejected_before_io(self):
        # Even a failed existence check could access a network share on Windows.
        with ExitStack() as stack:
            probes = []
            for module, attrs in (
                    (os, ('stat', 'lstat', 'listdir', 'scandir', 'open', 'makedirs', 'mkdir')),
                    (os.path, ('exists', 'lexists', 'isfile', 'isdir', 'islink',
                               'isjunction', 'realpath')),
                    (builtins, ('open',)), (io, ('open',))):
                for attr in attrs:
                    if hasattr(module, attr):
                        probes.append(stack.enter_context(patch.object(
                            module, attr, side_effect=AssertionError('Unexpected file access'))))
            probes.append(stack.enter_context(patch.object(
                ctypes.windll.kernel32, 'GetDriveTypeW',
                side_effect=AssertionError('Unexpected drive lookup'))))
            for name in (r'\\test.invalid\share\events', '//test.invalid/share/events',
                         r'\\?\UNC\test.invalid\share\events', r'\\?\C:\events',
                         r'\\.\C:\events', r'C:events', r'C:\ONEDRI~1\events',
                         r'C:\CON\events', r'\events'):
                with self.subTest(name=name), self.assertRaises(EvidenceError):
                    checked_dir(name)
            for probe in probes:
                probe.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows drive types')
    def test_mapped_drive_denied_even_for_local_looking_name(self):
        with patch.object(ctypes.windll.kernel32, 'GetDriveTypeW', return_value=4) as drive:
            with self.assertRaises(EvidenceError):
                checked_dir(str(self.events))
            drive.assert_called()

    def test_parent_references_and_overlapping_directories(self):
        for snap, log in (('../events', 'logs'), ('events', '../logs'),
                          ('events', 'events'), ('events', 'events/logs'),
                          ('logs/events', 'logs'), ('events', str(self.events))):
            with self.subTest(snap=snap, log=log), self.assertRaises(EvidenceError):
                validate_dirs(str(self.root), snap, log)

    @unittest.skipUnless(os.name == 'nt', 'Windows OneDrive roots')
    def test_sync_root_and_descendants_rejected_at_use(self):
        with patch.dict(os.environ, {'OneDrive': str(self.root)}):
            with self.assertRaises(EvidenceError):
                checked_dir(str(self.root))
            with self.assertRaises(EvidenceError):
                checked_dir(str(self.events))
            with self.assertRaises(EvidenceError):
                checked_shot(str(self.old), str(self.events))
            with self.assertRaises(EvidenceError):
                save_snapshot(self.frame, 'events', 't1', root=str(self.root))
        self.assertEqual(list(self.events.iterdir()), [self.old])
        self.assertEqual(self.old.read_bytes(), self.jpeg)

    def test_hard_link_inside_events_is_not_safe_to_open(self):
        other = self.root / 'outside.jpg'
        os.link(self.old, other)
        with self.assertRaises(EvidenceError):
            checked_shot(str(self.old), str(self.events))
        self.assertEqual(other.read_bytes(), self.jpeg)

    @unittest.skipUnless(os.name == 'nt', 'Windows reparse attributes')
    def test_reparse_point_appearing_after_configuration_blocks_access(self):
        validate_dirs(str(self.root), 'events', 'logs')
        original = Path.lstat

        def changed(path):
            if path == self.events:
                return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                                       st_mode=stat.S_IFDIR)
            return original(path)

        with patch.object(Path, 'lstat', changed):
            with self.assertRaises(EvidenceError):
                checked_dir(str(self.events / 'child'))
            with self.assertRaises(EvidenceError):
                checked_shot(str(self.old), str(self.events))
            with self.assertRaises(EvidenceError):
                save_snapshot(self.frame, 'events', 't1', root=str(self.root))
        self.assertEqual(list(self.events.iterdir()), [self.old])

    def test_mixed_directory_is_not_adopted(self):
        foreign = self.events / 'other.jpg'
        foreign.write_bytes(self.jpeg)
        with self.assertRaises(EvidenceError):
            save_snapshot(self.frame, 'events', 't1', root=str(self.root))
        self.assertEqual(set(self.events.iterdir()), {foreign, self.old})
        self.assertEqual(foreign.read_bytes(), self.jpeg)

    def test_copy_from_another_evidence_directory_is_not_managed(self):
        src = Path(save_snapshot(self.frame, 'other', 't1', root=str(self.root)))
        save_snapshot(self.frame, 'events', 't2', root=str(self.root))
        copied = self.events / src.name
        copied.write_bytes(src.read_bytes())
        with self.assertRaises(EvidenceError):
            checked_shot(str(copied), str(self.events), managed_only=True)
        with self.assertRaises(EvidenceError):
            checked_shot(str(copied), str(self.events))
        self.assertEqual(copied.read_bytes(), src.read_bytes())

    def test_legacy_is_readable_only_inside_dedicated_directory(self):
        self.assertEqual(Path(checked_shot(str(self.old), str(self.events))), self.old)
        outside = self.root / self.old.name
        outside.write_bytes(self.jpeg)
        wrong_type = self.old.with_suffix('.txt')
        wrong_type.write_bytes(self.jpeg)
        for path, managed in ((self.old, True), (outside, False), (wrong_type, False)):
            with self.subTest(path=path), self.assertRaises(EvidenceError):
                checked_shot(str(path), str(self.events), managed_only=managed)
        self.assertEqual(self.old.read_bytes(), self.jpeg)

    def test_same_second_and_same_task_never_overwrite_history(self):
        # This timestamp and task would produce exactly self.old with the old writer.
        with patch.object(time, 'strftime', return_value='20200101_000000'):
            paths = [Path(save_snapshot(self.frame + offset, 'events', 't1',
                                        root=str(self.root), bench=bench))
                     for offset, bench in ((10, False), (20, False), (30, True))]
        self.assertEqual(len(set(paths + [self.old])), 4)
        self.assertEqual(self.old.read_bytes(), self.jpeg)
        for path, expected in zip(paths, (42, 52, 62)):
            self.assertEqual(path.parent, self.events / 'testbench' if expected == 62 else self.events)
            self.assertEqual(Path(checked_shot(str(path), str(self.events), managed_only=True)),
                             path)
            image = cv2.imdecode(np.frombuffer(path.read_bytes(), np.uint8), cv2.IMREAD_COLOR)
            self.assertEqual(image.shape, self.frame.shape)
            self.assertEqual(int(image.mean()), expected)


if __name__ == '__main__':
    unittest.main()
