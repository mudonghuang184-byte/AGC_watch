"""临时存证、模拟时钟与离屏定时器。不修改系统时间，不使用现场目录。"""

import os
import time
import unittest
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from agc_watch import config, evidence
from agc_watch.store import EventStore


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.clock = self.enterContext(patch('agc_watch.store.time', wraps=time))
        self.clock.time.return_value = datetime(2026, 1, 1, 23, 50).timestamp()
        self.clock.monotonic.return_value = 0
        self.store = EventStore(self.root, keep_days=2)

    def advance(self, seconds):
        self.clock.time.return_value += seconds
        self.clock.monotonic.return_value += seconds

    def shot(self, *, bench=False):
        p = Path(evidence.save_snapshot(np.zeros((8, 12, 3), np.uint8), 'events',
                                       't1', root=self.root, bench=bench))
        stamp = self.clock.time.return_value
        os.utime(p, (stamp, stamp))
        return p

    def test_no_events_across_midnight_and_exact_two_day_boundary(self):
        store = self.store
        shot = self.shot()
        log = Path(store.append({'level': '信息'}))
        self.advance(600)
        boundary = self.shot(bench=True)
        self.assertEqual(store.maintain(), (0, 0))
        self.assertTrue(shot.exists() and log.exists())
        self.advance(86400)
        self.assertEqual(store.maintain(), (1, 1))
        self.assertFalse(shot.exists() or log.exists())
        self.assertTrue(boundary.exists())
        self.assertEqual(store.days(), [])
        with patch.object(store, 'prune') as cleanup:
            self.advance(60)
            store.maintain()
            cleanup.assert_not_called()

    def test_clock_jump_across_midnight_does_not_become_safe_on_next_tick_or_append(self):
        store = self.store
        shot = self.shot()
        log = Path(store.append({'level': '信息'}))
        self.advance(86400)
        self.assertEqual(store.maintain(), (0, 0))
        self.clock.time.return_value += 3600
        self.assertTrue(store.append({'level': '信息', 'action': 'ack'}))
        self.assertEqual(store.tail(1)[0]['action'], 'ack')
        self.assertIn('时间', store.cleanup_error)
        self.advance(300)
        self.assertEqual(store.maintain(), (0, 0))
        self.assertEqual(store.prune(), (0, 0))
        self.assertTrue(shot.exists() and log.exists())
        self.clock.time.return_value -= 3600
        self.advance(300)
        self.assertEqual(store.maintain(), (1, 1))
        self.assertFalse(store.cleanup_error)

    def test_rollback_and_time_zone_change_pause_deletion(self):
        shot = self.shot()
        self.advance(86400 + 600)
        self.clock.time.return_value -= 3600
        self.assertEqual(self.store.maintain(), (0, 0))
        self.assertIn('时间', self.store.cleanup_error)
        self.clock.time.return_value += 3600
        self.advance(300)
        offset, zone = self.store._clock
        with patch('agc_watch.store.clock_reference', return_value=(offset, zone + 3600)):
            self.assertEqual(self.store.maintain(), (0, 0))
        self.assertTrue(shot.exists())

    def test_recheck_clock_before_removing_a_candidate(self):
        shot = self.shot()
        self.advance(2 * 86400)

        def jumped(*args, **kwargs):
            self.clock.time.return_value += 3600
            yield str(shot)

        with patch.object(evidence, 'managed_shots', jumped):
            self.assertEqual(self.store.maintain(), (0, 0))
        self.assertTrue(shot.exists())
        self.assertIn('时间', self.store.cleanup_error)

    def test_retry_at_300_seconds_with_no_log_directory(self):
        shot = self.shot()
        self.advance(2 * 86400)
        with patch('agc_watch.store.os.remove', side_effect=PermissionError) as remove:
            self.store.maintain()
            self.assertTrue(self.store.cleanup_error)
            self.advance(299)
            self.store.maintain()
            remove.assert_called_once_with(str(shot))
        self.advance(1)
        self.assertEqual(self.store.maintain(), (0, 1))
        self.assertFalse(self.store.cleanup_error)
        self.assertFalse((self.root / 'logs').exists())

    def test_incremental_cleanup_can_yield_to_an_alarm_and_rechecks_the_clock(self):
        images = [self.shot() for _ in range(3)]
        self.advance(2 * 86400)
        self.assertIsNone(self.store.maintain(budget=0))
        self.assertEqual(sum(p.exists() for p in images), 2)
        self.assertTrue(self.store.append({'level': '严重', 'text': '首报'}, maintain=False))
        self.assertEqual(self.store.tail()[0]['text'], '首报')
        self.assertEqual(sum(p.exists() for p in images), 2)
        self.clock.time.return_value += 3600
        self.assertEqual(self.store.maintain(budget=0), (0, 1))
        self.assertIn('时间', self.store.cleanup_error)
        self.assertEqual(sum(p.exists() for p in images), 2)
        self.clock.time.return_value -= 3600
        self.advance(300)
        self.assertEqual(self.store.maintain(), (0, 2))

    def test_previous_managed_and_untagged_files_survive_restart_and_new_writes(self):
        logs, shots = self.root / 'logs', self.root / 'events'
        logs.mkdir()
        (shots / 'testbench').mkdir(parents=True)
        token = 'f' * 32
        for folder, kind in ((logs, 'logs'), (shots, 'shots')):
            (folder / ('.agc-watch-%s.id' % kind)).write_text(token, encoding='ascii')
        day = self.store.today()
        log = self.store.log_path()
        row = ('\t'.join([day + ' 10:12:13', '严重', 't1', 'old'] + [''] * 7
                         + ['agc:%s:%s' % (token, day)]) + '\n').encode('utf8')
        log.write_bytes(row)
        self.assertTrue(self.store.append({'level': '信息'}))
        self.assertTrue(log.read_bytes().startswith(row))
        self.assertNotIn(b'agc2:', log.read_bytes())
        name = '20200101_010101_agc_%s_%s_t1.jpg' % (token, 'e' * 32)
        for p in (shots / name, shots / 'testbench' / ('TB_' + name),
                  shots / '20200101_010101_t1.jpg', logs / 'AGC-2020-01-01.log'):
            p.write_bytes(b'original')
            os.utime(p, (1577880000, 1577880000))
        old = {p: (p.read_bytes(), p.stat().st_mtime_ns)
               for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(len(list(evidence.managed_shots(shots))), 2)
        self.advance(86400)
        current = Path(self.store.append({'level': '信息'}))
        new = self.shot()
        bench = self.shot(bench=True)
        self.advance(2 * 86400)
        self.assertEqual(EventStore(self.root, keep_days=2).maintain(), (1, 2))
        self.assertFalse(any(p.exists() for p in (current, new, bench)))
        self.assertEqual(EventStore(self.root, keep_days=2).maintain(), (0, 0))
        self.assertEqual({p: (p.read_bytes(), p.stat().st_mtime_ns) for p in old}, old)

    def test_idle_window_timer_rechecks_current_settings_without_resetting_clock(self):
        from agc_watch.ui import main_window as ui

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        app = ui.QApplication.instance() or ui.QApplication([])
        self.enterContext(patch.object(ui, 'ROOT', str(self.root)))
        self.enterContext(patch.object(ui.QSystemTrayIcon, 'isSystemTrayAvailable', return_value=False))
        self.enterContext(patch.object(ui.MainWindow, '_auto_preview'))
        path = self.root / 'test.json'
        cfg = config.load_config(path)
        cfg['source']['type'] = 'external'
        cfg['store']['keep_days'] = 2
        config.save_config(cfg, path)
        win = ui.MainWindow(str(path))
        self.addCleanup(win.deleteLater)
        self.addCleanup(win.close)
        app.processEvents()
        timer = win._maintenance_timer
        self.assertTrue(timer.isActive())
        self.assertFalse(win._tick.isActive())
        self.assertEqual(timer.interval(), 60000)
        self.assertFalse((self.root / 'events').exists())
        shot = self.shot()
        self.advance(86400)
        self.clock.time.return_value += 3600
        changed = deepcopy(win.cfg)
        changed['store']['log_dir'] = 'other'
        self.assertTrue(win._apply_settings(changed))
        timer.timeout.emit()
        self.assertIn('时间', win.status_maintenance.text())
        self.assertTrue(shot.exists())
        self.clock.time.return_value -= 3600
        self.advance(600)
        timer.timeout.emit()
        self.assertFalse(shot.exists())
        self.assertFalse(win.status_maintenance.text())
        self.assertFalse((self.root / 'other').exists())
        self.assertEqual(win.table.rowCount(), 0)
        win.close()
        self.assertFalse(timer.isActive())

    def test_console_no_frames_or_events_still_maintains_without_creating_logs(self):
        from agc_watch import app

        cfg = deepcopy(config.DEFAULT_CONFIG)
        cfg['store']['keep_days'] = 2
        shot = self.shot()
        self.clock.sleep = Mock()

        def read():
            if self.clock.monotonic.return_value:
                raise KeyboardInterrupt
            self.advance(2 * 86400)
            return None, 0, 0

        with patch.object(app, 'time', self.clock), patch.object(app, 'log'), \
                patch.object(app, 'create_source') as source:
            src = source.return_value.start.return_value
            src.read.side_effect = read
            self.assertEqual(app.run_live(Mock(events=None, verbose=False), cfg, self.root), 0)
            src.stop.assert_called_once()
        self.assertFalse(shot.exists())
        self.assertFalse((self.root / 'logs').exists())

    def test_badge_uses_elapsed_time_even_with_zero_start_tick(self):
        from agc_watch.ui.main_window import MainWindow

        win = Mock(cfg=config.DEFAULT_CONFIG, _start_ts=0, _source_offline=False)
        with patch('agc_watch.ui.main_window.time.monotonic', return_value=65):
            MainWindow._refresh_badge(win)
        self.assertIn('00:01:05', win.badge.setText.call_args.args[0])
