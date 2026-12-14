"""离屏模拟界面停止消费与回放控制，不读取屏幕、文件或设备。"""

import os
import unittest
from unittest.mock import Mock, patch

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from agc_watch.ui.main_window import MainWindow
from agc_watch.ui.worker import MonitorWorker, to_qimage


def frame(pixel):
    return np.full((40, 100, 3), pixel, np.uint8)


class PreviewQueueTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def bind(self, worker):
        win = Mock(worker=worker)
        MainWindow._connect_worker(win)
        self.wakes = []
        worker.preview_ready.connect(lambda: self.wakes.append(1), Qt.DirectConnection)
        return win

    def test_slow_gui_keeps_only_latest_full_frame_without_throttling_events(self):
        class Burst(MonitorWorker):
            def run(self):
                raw = np.empty((1080, 1920, 3), np.uint8)
                for i in range(60):
                    raw.fill(i)
                    self.frame_ready.emit(to_qimage(raw))
                    self.health.emit({'seq': i})
                    self.tasks_ready.emit({'t': i})
                    if i % 10 == 0:
                        self.event_ready.emit({'level': '严重', 'ts': i})

        worker = Burst({})
        win = self.bind(worker)
        worker.start()
        self.assertTrue(worker.wait(10000))
        win.on_frame.assert_not_called()
        self.assertEqual(len(self.wakes), 1)
        self.app.processEvents()
        win.on_frame.assert_called_once()
        latest = win.on_frame.call_args.args[0]
        self.assertEqual((latest.width(), latest.height()), (1920, 1080))
        self.assertEqual(latest.pixelColor(1919, 1079).blue(), 59)
        win.on_health.assert_called_once_with({'seq': 59})
        self.assertEqual(win.on_tasks.call_count, 60)
        self.assertEqual([c.args[0]['ts'] for c in win.on_event.call_args_list],
                         list(range(0, 60, 10)))

    def test_offline_clear_precedes_reconnected_frame_when_gui_is_busy(self):
        worker = MonitorWorker({})
        win = self.bind(worker)
        order = []
        win.on_event.side_effect = lambda ev: order.append(ev['level'])
        win.on_frame.side_effect = lambda img: order.append(img.pixelColor(0, 0).red())
        worker.frame_ready.emit(to_qimage(frame(1)))
        worker._device_event('离线')
        worker._device_event('恢复', level='恢复')
        worker.frame_ready.emit(to_qimage(frame(2)))
        self.assertEqual(len(self.wakes), 1)
        self.app.processEvents()
        self.app.processEvents()
        self.assertEqual(order, ['警告', '恢复', 2])

    def test_seek_and_stop_discard_pending_images(self):
        for action in ('seek', 'stop'):
            worker = MonitorWorker({}, replay={'path': 'fixture'})
            win = self.bind(worker)
            worker.frame_ready.emit(to_qimage(frame(1)))
            if action == 'seek':
                worker.replay_seek(2)
            else:
                worker.stop()
            worker.frame_ready.emit(to_qimage(frame(2)))
            self.app.processEvents()
            win.on_frame.assert_not_called()

    @patch('agc_watch.ui.worker.ReplaySource')
    def test_stop_before_run_does_not_open_decoder(self, source):
        worker = MonitorWorker({}, replay={'path': 'fixture'})
        win = self.bind(worker)
        worker.stop()
        worker.run()
        self.app.processEvents()
        source.assert_not_called()
        win._on_failed.assert_not_called()
        self.assertFalse(self.wakes)

    @patch('agc_watch.ui.worker.time')
    @patch('agc_watch.ui.worker.ReplaySource')
    @patch('agc_watch.ui.worker.Monitor')
    def test_replay_judges_every_frame_and_flushes_last_on_end(self, monitor, source, clock):
        clock.monotonic.return_value = 0
        clock.time.side_effect = lambda: 1000 + clock.time.call_count
        monitor.return_value.offer.return_value = None
        src = source.return_value
        src.duration, src.fps = 100, 1000
        src.read_next.side_effect = [(frame(i), i) for i in range(12)] + [(None, 0)]
        worker = MonitorWorker({}, replay={'path': 'fixture'})
        win = self.bind(worker)
        sent = []
        worker.frame_ready.connect(sent.append)
        worker.run()
        self.app.processEvents()
        win._on_failed.assert_not_called()
        self.assertEqual(monitor.return_value.offer.call_count, 12)
        self.assertEqual(len(sent), 2)
        self.assertEqual(len(self.wakes), 1)
        self.assertEqual(win.on_frame.call_args.args[0].pixelColor(0, 0).blue(), 11)
        win._on_replay_state.assert_called_once()
        self.assertEqual(win._on_replay_state.call_args.args[0]['t'], 11)
        self.assertFalse(win._on_replay_state.call_args.args[0]['playing'])

    @patch('agc_watch.ui.worker.time.monotonic', return_value=0)
    @patch('agc_watch.ui.worker.ReplaySource')
    def test_pause_and_seek_show_latest_once_per_position(self, source, _clock):
        src = source.return_value
        src.duration, src.fps = 100, 1000
        src.read_next.side_effect = [(frame(1), 0), (frame(2), 1)]
        src.read_at.return_value = (frame(7), 7)
        worker = MonitorWorker({}, replay={'path': 'fixture'})
        win = self.bind(worker)
        worker._judge = lambda _m, _f, t, _cfg: worker.replay_pause(True) if t == 1 else None
        pauses = []
        retained = []

        def pause_tick(ms):
            pauses.append(ms)
            self.app.processEvents()
            if len(pauses) == 5:
                worker._hist['t1'] = [0.5]
                worker._prev_rois['t1'] = (frame(2), '12:10:00')
                worker.replay_seek(7)
                worker.replay_pause(True)
            elif len(pauses) == 6:
                retained.extend(worker._prev_rois)
            elif len(pauses) == 10:
                worker.stop()

        worker.msleep = pause_tick
        worker.run()
        self.app.processEvents()
        win._on_failed.assert_not_called()
        self.assertEqual(len(self.wakes), 2)
        self.assertFalse(worker._hist)
        self.assertFalse(retained)
        self.assertEqual([c.args[0].pixelColor(0, 0).blue()
                          for c in win.on_frame.call_args_list], [2, 7])
        self.assertEqual([(c.args[0]['t'], c.args[0]['playing'])
                          for c in win._on_replay_state.call_args_list], [(1, False), (7, False)])
