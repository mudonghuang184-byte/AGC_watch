"""存证回归仅使用临时目录；模拟日期、删除失败及系统打开操作。"""

import os
import time
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from agc_watch.config import load_config, save_config
from agc_watch.evidence import EvidenceError, save_snapshot, validate_dirs
from agc_watch.store import EventStore
from agc_watch.ui.main_window import MainWindow


class EvidenceStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = EventStore(self.root, keep_days=2)
        self.logs = self.root / 'logs'
        self.shots = self.root / 'events'
        self.logs.mkdir()
        self.shots.mkdir()
        self.old_log = self.logs / 'AGC-2020-01-01.log'
        self.old_log.write_bytes(b'2020-01-01 12:00:00\tinfo\tt1\tlegacy\t\r\n')
        self.old_shot = self.shots / '20200101_120000_t1.jpg'
        self.old_shot.write_bytes(b'legacy')
        os.utime(self.old_shot, (1577880000, 1577880000))
        self.frame = np.zeros((12, 16, 3), np.uint8)

    def dated_log(self, store, day):
        with patch.object(store, 'today', return_value=day), patch.object(store, 'prune'):
            path = store.append({'level': '信息', 'text': 'test'})
        self.assertTrue(path)
        return Path(path)

    def expired_shot(self):
        path = Path(save_snapshot(self.frame, 'events', 't1', root=self.root))
        os.utime(path, (1577880000, 1577880000))
        return path

    def test_read_and_prune_never_adopt_or_change_existing_files(self):
        def snapshot():
            return {p: (p.read_bytes(), p.stat().st_mtime_ns)
                    for p in self.root.rglob('*') if p.is_file()}

        before = snapshot()
        validate_dirs(self.root, 'events', 'logs')
        self.assertEqual(self.store.tail(day='2020-01-01')[0]['text'], 'legacy')
        self.assertEqual(self.store.prune(), (0, 0))
        self.assertEqual(snapshot(), before)
        self.assertTrue(self.store.append({'level': '信息'}))
        save_snapshot(self.frame, 'events', 't1', root=self.root)
        self.assertEqual(EventStore(self.root).prune(), (0, 0))
        after = snapshot()
        for path in before:
            self.assertEqual(before[path], after[path])

    def test_append_to_old_daily_log_preserves_prefix_and_excludes_it_from_retention(self):
        before = self.old_log.read_bytes()
        self.assertEqual(self.dated_log(self.store, '2020-01-01'), self.old_log)
        appended = self.old_log.read_bytes()
        self.assertTrue(appended.startswith(before))
        self.assertNotIn(b'agc:', appended)
        self.assertEqual(len(self.store.tail(day='2020-01-01')), 2)
        self.assertEqual(self.store.prune(), (0, 0))
        self.assertEqual(self.old_log.read_bytes(), appended)

    def test_retention_requires_matching_directory_and_log_date(self):
        expired = self.dated_log(self.store, '2020-01-02')
        image = self.expired_shot()
        renamed = self.logs / 'AGC-2020-01-03.log'
        renamed.write_bytes(expired.read_bytes())
        foreign = self.dated_log(EventStore(self.root / 'other'), '2020-01-04')
        copied = self.logs / foreign.name
        copied.write_bytes(foreign.read_bytes())
        unrelated = self.shots / 'holiday.jpg'
        unrelated.write_bytes(b'other')
        os.utime(unrelated, (1577880000, 1577880000))
        fresh = Path(save_snapshot(self.frame, 'events', 't1', root=self.root))
        keep = (self.old_log, self.old_shot, renamed, copied, unrelated, fresh)
        preserved = {p: p.read_bytes() for p in keep}
        self.assertEqual(EventStore(self.root, keep_days=2).prune(), (1, 1))
        self.assertFalse(expired.exists())
        self.assertFalse(image.exists())
        self.assertEqual({p: p.read_bytes() for p in keep}, preserved)

    def test_failed_cleanup_cannot_undo_ack_and_retries_later(self):
        expired = self.expired_shot()
        # 两个时钟等速前进，只模拟删除失败；单独改一个时钟会触发校时保护。
        origin = time.time() - time.monotonic()
        with patch('agc_watch.store.time.monotonic', return_value=time.monotonic()) as clock, \
                patch('agc_watch.store.time.time', side_effect=lambda: origin + clock.return_value):
            with patch('agc_watch.store.os.remove', side_effect=PermissionError) as delete:
                self.assertTrue(self.store.append({'level': '信息', 'action': 'ack'}))
                self.assertEqual(self.store.tail(1)[0]['action'], 'ack')
                self.assertTrue(self.store.cleanup_error)
                clock.return_value += 299
                self.assertTrue(self.store.append({'level': '信息'}))
                delete.assert_called_once_with(str(expired))
            clock.return_value += 2
            self.assertTrue(self.store.append({'level': '信息'}))
        self.assertFalse(expired.exists())
        self.assertFalse(self.store.cleanup_error)
        self.assertEqual(self.old_shot.read_bytes(), b'legacy')

    def test_bench_retention_does_not_follow_other_subdirectories_or_old_tb_files(self):
        legacy = self.shots / 'TB_20200101_120000_t1.jpg'
        legacy.write_bytes(b'prior')
        bench = Path(save_snapshot(self.frame, 'events', 't1', root=self.root, bench=True))
        self.assertEqual(bench.parent, self.shots / 'testbench')
        copy = self.shots / 'other' / bench.name
        copy.parent.mkdir()
        copy.write_bytes(bench.read_bytes())
        for p in (legacy, bench, copy):
            os.utime(p, (1577880000, 1577880000))
        self.assertEqual(self.store.prune(), (0, 1))
        self.assertFalse(bench.exists())
        self.assertEqual(legacy.read_bytes(), b'prior')
        self.assertTrue(copy.is_file())

    def test_old_overlapping_settings_allow_read_but_not_write_or_cleanup(self):
        expired = self.dated_log(self.store, '2020-01-02')
        for folder in ('logs', 'logs/events'):
            store = EventStore(self.root, snap_dir=folder)
            self.assertEqual(store.tail(day='2020-01-01')[0]['text'], 'legacy')
            self.assertFalse(store.append({'level': '信息'}))
            self.assertEqual(store.prune(), (0, 0))
            self.assertTrue(store.cleanup_error)
            self.assertTrue(expired.exists())

    def test_log_folder_does_not_depend_on_process_working_directory(self):
        with chdir(self.logs):
            self.assertTrue(self.store.append({'level': '信息', 'text': 'valid'}))
            self.assertEqual(self.store.tail(1)[0]['text'], 'valid')

    def test_crash_logs_coexist_without_overwrite_or_automatic_deletion(self):
        from agc_watch import gui

        old = self.logs / 'crash_20200101_120000.log'
        old.write_bytes(b'history')
        validate_dirs(self.root, 'events', 'logs')
        self.assertTrue(self.store.append({'level': '信息'}))
        with patch.object(gui, '__file__', str(self.root / 'agc_watch' / 'gui.py')), \
                patch('time.strftime', return_value='20200101_120000'):
            paths = [Path(gui._write_crash_log(msg)) for msg in ('one', 'two')]
        self.assertEqual(len(set(paths)), 2)
        self.assertTrue(all(p.parent == self.logs for p in paths))
        self.assertEqual(self.store.prune(), (0, 0))
        self.assertEqual([p.read_bytes() for p in (old, *paths)], [b'history', b'one', b'two'])

    def test_invalid_marker_or_linked_log_is_not_replaced(self):
        marker = self.logs / '.agc-watch-logs.id'
        marker.write_bytes(b'broken')
        with self.assertRaises(EvidenceError):
            validate_dirs(self.root, 'events', 'logs')
        self.assertFalse(self.store.append({'level': '信息'}))
        self.assertEqual(marker.read_bytes(), b'broken')
        os.link(self.old_log, self.store.today_path())
        with self.assertRaises(EvidenceError):
            self.store.log_path()
        self.assertEqual(self.store.prune(), (0, 0))
        self.assertTrue(self.old_log.is_file())

    def test_invalid_settings_leave_original_config_untouched(self):
        path = self.root / 'config.json'
        save_config(load_config(path), path)
        prior = path.read_bytes()
        for change in (dict(dir='../outside'), dict(dir='logs/sub'), dict(log_dir='events'),
                       dict(save_snapshot='false'), dict(dir=[]), dict(log_dir='')):
            cfg = load_config(path)
            cfg['store'].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                save_config(cfg, path)
            self.assertEqual(path.read_bytes(), prior)
            self.assertFalse(Path(str(path) + '.bak').exists())

    def test_log_viewer_rechecks_paths_and_never_opens_arbitrary_files(self):
        win = Mock(event_store=self.store)
        item = win.table.item.return_value
        with patch.object(os, 'startfile', create=True) as launch:
            item.data.return_value = str(self.old_shot)
            MainWindow._open_shot(win, 0, 0)
            launch.assert_called_once_with(str(self.old_shot))
            launch.reset_mock()
            item.data.return_value = str(self.root / self.old_shot.name)
            MainWindow._open_shot(win, 0, 0)
            item.data.return_value = str(self.shots / '20200101_120000_t1.exe')
            MainWindow._open_shot(win, 0, 0)
            win.event_store = EventStore(self.root, log_dir='../other')
            MainWindow._open_log_dir(win)
            MainWindow._open_today_log(win)
            launch.assert_not_called()
            self.assertEqual(win._toast.call_count, 4)
