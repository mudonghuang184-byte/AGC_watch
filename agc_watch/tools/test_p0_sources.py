# -*- coding: utf-8 -*-
"""使用合成帧、模拟时钟和离屏控件；不打开真实来源。"""
import os
import threading
import unittest
from copy import deepcopy
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtWidgets import QApplication, QComboBox, QDialog

from agc_watch import app
from agc_watch.config import DEFAULT_CONFIG, active_tasks, make_task
from agc_watch.runner import Monitor
from agc_watch.source import ExternalSource, create_source, winsnap
from agc_watch.source.base import FrameFreshness
from agc_watch.ui.main_window import MainWindow, QTimer
from agc_watch.ui.settings_dialog import SettingsDialog
from agc_watch.ui.side_panel import load_window_choices
from agc_watch.ui.worker import MonitorWorker, to_qimage

FRAME = np.random.default_rng(5).integers(0, 255, (80, 160, 3), dtype=np.uint8)


def task(name, scope='video'):
    return make_task(name, name, [0, 0, 1, 1], T_s=10, scope=scope,
                     checks={'freeze': {'on': True, 'ocr_text': False, 'D': 121}})


class LiveTest(unittest.TestCase):
    def test_cli_replay_uses_video_coordinates_even_after_desktop_monitoring(self):
        cfg = deepcopy(DEFAULT_CONFIG)
        cfg['source']['type'] = 'screen'
        cfg['tasks'] = [task('desktop', 'desk'), task('video')]
        with patch.object(app, 'ReplaySource') as replay, patch.object(app, 'Monitor') as monitor, \
                patch.object(app, 'log'):
            replay.return_value.frames.return_value = []
            app.run_replay(Mock(csv=None, replay='fixture.mp4'), cfg)
        self.assertEqual([t['id'] for t in monitor.call_args.args[0]['tasks']], ['video'])
        self.assertEqual(cfg['source']['type'], 'screen')

    def test_invalid_or_replayed_timestamps(self):
        gate = FrameFreshness()
        for i, ts in enumerate((0, 90, 101, float('nan'), float('inf'))):
            self.assertEqual(gate.check(FRAME, ts, i, 100, 10), 'offline')
        self.assertEqual(gate.check(FRAME, 100, 5, 100, 10), 'fresh')
        self.assertEqual(gate.check(FRAME, 100, 4, 100, 10), 'offline')
        self.assertEqual(gate.check(None, 0, 5, 100, 10), 'offline')

    def test_external_start_drops_previous_run(self):
        src = ExternalSource()
        src.push(FRAME)
        src.start()
        self.assertIsNone(src.read()[0])
        src.push(FRAME)
        np.testing.assert_array_equal(src.read()[0], FRAME)

    def test_disconnect_then_genuine_freeze(self):
        cfg = deepcopy(DEFAULT_CONFIG)
        cfg['tasks'] = [task('t1')]
        cfg['store']['save_snapshot'] = False
        source = Mock()
        source.describe.return_value = '合成画面'
        source.note = ''
        worker = MonitorWorker(cfg, source)
        events, samples, health = [], [], []
        worker.event_ready.connect(events.append)
        worker.tasks_ready.connect(samples.append)
        worker.health.connect(health.append)
        # 缓存时间戳即使被刷新，只要序号不变，30 秒就必须停判。
        ticks = iter([0, 10, 20, 30, 100, 170] + list(range(180, 321, 10)))

        def read():
            t = next(ticks)
            clock.monotonic.return_value = t
            if t < 180:
                return FRAME, clock.time(), 1
            return FRAME[::2].copy(), clock.time(), 2 + int((t - 180) / 10)

        source.read.side_effect = read
        worker.msleep = lambda _: worker.stop() if clock.monotonic() == 320 else None
        with patch('agc_watch.ui.worker.time') as clock, \
                patch('agc_watch.source.base.time', clock):
            clock.monotonic.return_value = 0
            clock.time.side_effect = lambda: 1000 + clock.monotonic()
            clock.strftime.return_value = '00:00:00'
            worker._run_live()
        self.assertEqual([s['t'] for s in samples[:2]], [1000, 1180])
        self.assertEqual(len(health), len(samples))
        self.assertEqual(len(samples[1]['history']['t1']), 1)
        self.assertEqual([(e['level'], e['ts']) for e in events if e['kind'] == 'device'],
                         [('警告', 1030), ('恢复', 1180)])
        alarms = [e for e in events if e['kind'] == 'freeze' and e['level'] == '严重']
        self.assertEqual(len(alarms), 1)
        self.assertGreaterEqual(alarms[0]['ts'], 1180 + 121)
        self.assertFalse(alarms[0]['repeat'])

    def test_reconnect_does_not_clear_an_existing_freeze(self):
        monitor = Monitor({'tasks': [task('t1')]})
        events = [e for t in range(0, 131, 10) for e in monitor.step(FRAME, t)['events']]
        self.assertEqual([e['level'] for e in events], ['严重'])
        monitor.reset_evidence()
        for t in (180, 190, 200):
            self.assertFalse(monitor.step(FRAME, t)['events'])
        changed = monitor.step(255 - FRAME, 210)
        self.assertEqual([e['level'] for e in changed['events']], ['恢复'])


class SwitchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'):
            cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.cfg = deepcopy(DEFAULT_CONFIG)
        self.win = Mock(cfg=self.cfg, _ready=True)
        self.win._save_cfg.return_value = True
        self.win.stop.side_effect = lambda: setattr(self.win, 'worker', None)
        self.win._apply_settings.side_effect = lambda *a: MainWindow._apply_settings(self.win, *a)
        timer = patch.object(QTimer, 'singleShot')
        timer.start()
        self.addCleanup(timer.stop)

    def test_same_type_change_stops_before_save(self):
        for kind, params in [('usb', {'index': 1}), ('usb', {'width': 1280}),
                             ('stream', {'url': 'rtsp://example.invalid/b'}),
                             ('replay', {'path': 'b.mp4'}), ('screen', {'index': 1})]:
            with self.subTest(kind=kind, params=params):
                self.win.cfg['source']['type'] = kind
                cfg = deepcopy(self.win.cfg)
                cfg['source'][kind].update(params)
                self.win.worker = Mock()
                self.win._save_cfg.side_effect = lambda: self.win.worker is None
                with patch('agc_watch.ui.main_window.SettingsDialog') as dlg:
                    dlg.return_value.exec.return_value = QDialog.Accepted
                    dlg.return_value.result_cfg.return_value = cfg
                    MainWindow.open_settings(self.win)
                self.assertIs(self.win.cfg, cfg)
                self.assertIsNone(self.win.worker)
        self.win._push_config.assert_not_called()

    def test_inline_save_applies_immediately_and_cancel_discards_later_edit(self):
        dlg = SettingsDialog(self.cfg, save_inline=self.win._apply_settings)
        dlg.sp_usb_index.setValue(1)
        self.assertTrue(dlg._save_inline())
        self.win.stop.assert_called_once()
        dlg.sp_usb_index.setValue(2)
        dlg._collect()
        dlg.reject()
        self.assertEqual(self.win.cfg['source']['usb']['index'], 1)

    def test_failed_save_keeps_old_target_stopped(self):
        cfg = deepcopy(self.cfg)
        cfg['source']['usb']['index'] = 1
        self.win._save_cfg.return_value = False
        self.assertFalse(self.win._apply_settings(cfg))
        self.assertIs(self.win.cfg, self.cfg)
        self.assertIsNone(self.win.worker)
        self.win.notifier.set_config.assert_not_called()

    def test_inactive_source_edit_does_not_stop_live_target(self):
        cfg = deepcopy(self.cfg)
        cfg['source']['replay']['path'] = 'inactive.mp4'
        self.win._apply_settings(cfg)
        self.win.stop.assert_not_called()
        self.win._push_config.assert_not_called()

    def test_side_window_switch_and_region_isolation(self):
        src = self.cfg['source']
        src['type'] = 'screen'
        src['screen'].update(mode='window', hwnd=6, pid=100, title='目标')
        region = dict(task('r', 'desk'), region='r1')
        self.cfg['tasks'] = [region, task('manual', 'desk'), task('video')]
        self.win.panel.capture.return_value = {'hwnd': 7, 'pid': 101, 'title': '目标'}
        MainWindow._on_capture_changed(self.win)
        self.win.stop.assert_called_once()
        self.win.start.assert_not_called()
        cfg = self.win.cfg
        self.assertEqual(create_source(cfg).pid, 101)
        self.assertEqual([t['id'] for t in active_tasks(cfg)], ['manual'])
        self.assertEqual([t['enabled'] for t in cfg['tasks']], [True, False, True])
        cfg['source']['screen']['mode'] = 'regions'
        self.assertEqual(active_tasks(cfg)[0], region)

    def test_window_refresh_never_selects_first_or_reused_handle(self):
        combo = QComboBox()
        selected = dict(title='目标', hwnd=5, pid=10)
        other = dict(selected, pid=11)
        with patch.object(winsnap, 'list_windows', return_value=[other, selected]):
            load_window_choices(combo, selected)
            self.assertEqual(combo.currentIndex(), 1)
        with patch.object(winsnap, 'list_windows', return_value=[other]):
            load_window_choices(combo, selected)
            self.assertEqual(combo.currentData(), selected)
            self.assertIn('重新选择', combo.currentText())

    def test_queued_callbacks_from_old_worker_and_prefetch_are_ignored(self):
        class Sender(MonitorWorker):
            def run(self):
                pixel = self._cfg['source']['usb']['index']
                self.frame_ready.emit(to_qimage(np.full_like(FRAME, pixel)))
                self.event_ready.emit({'kind': 'device'})

        calls = []
        self.win.on_event.side_effect = lambda _: calls.append(threading.get_ident())
        cfg_b = deepcopy(self.cfg)
        cfg_b['source']['usb']['index'] = 1
        workers = [Sender(self.cfg), Sender(cfg_b)]
        for worker in workers:
            self.win.worker = worker
            MainWindow._connect_worker(self.win)
            worker.start()
            self.assertTrue(worker.wait(2000))
        self.app.processEvents()
        self.assertEqual(calls, [threading.get_ident()])
        self.win._on_worker_finished.assert_called_once()
        self.win._prefetch.generation = 2
        MainWindow._on_prefetch(self.win, 1, FRAME, '')
        self.win.on_frame.assert_called_once()
        self.assertEqual(self.win.on_frame.call_args.args[0].pixelColor(0, 0).blue(), 1)


if __name__ == '__main__':
    unittest.main()
