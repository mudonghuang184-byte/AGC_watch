"""离屏验证主窗、测试台和采集线程退出。只用临时日志和合成事件。"""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch
from uuid import uuid4

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from agc_watch import config
from agc_watch.ui import main_window as ui
from agc_watch.ui import test_dialog as bench
from agc_watch.vision import ocr


def alarm():
    return dict(time='12:00:00', level='严重', task='测试', task_id='t1', action='open',
                kind='freeze', incident=uuid4().hex, text='合成告警', shot='')


class FinishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.path = Path(tmp) / 'fixture.json'
        cfg = config.load_config(self.path)
        cfg['source']['type'] = 'external'
        cfg['notify'].update(sound=False, tray=False, popup=True)
        cfg['store']['save_snapshot'] = False
        config.save_config(cfg, self.path)
        self.enterContext(patch.object(ui, 'ROOT', tmp))
        self.enterContext(patch.object(ui.QSystemTrayIcon, 'isSystemTrayAvailable', return_value=False))
        self.enterContext(patch.object(bench, 'demo_ref_path', return_value=''))
        self.enterContext(patch.object(ocr, 'available', return_value=False))
        self.enterContext(patch.object(ocr, 'status', return_value={'available': False, 'label': '离线'}))
        self.notify = self.enterContext(patch.object(ui.Notifier, 'notify'))
        self.win = ui.MainWindow(str(self.path))
        self.addCleanup(self.win.deleteLater)
        self.addCleanup(self.win.close)

    def bench(self):
        self.win.open_testbench()
        dlg = self.win._test_dlg
        self.addCleanup(dlg.close)
        self.assertTrue(dlg._worker.isRunning())
        return dlg

    def test_no_tray_close_really_leaves_event_loop_and_can_restart(self):
        win = self.win
        dlg = self.bench()
        win.show()
        win.on_event(alarm())
        self.addCleanup(self.app.setQuitOnLastWindowClosed, self.app.quitOnLastWindowClosed())
        self.app.setQuitOnLastWindowClosed(False)
        watchdog = QTimer()
        watchdog.setSingleShot(True)
        watchdog.timeout.connect(lambda: self.app.exit(7))
        watchdog.start(1500)
        QTimer.singleShot(0, win.close)
        self.assertEqual(self.app.exec(), 0)
        watchdog.stop()
        self.assertIsNone(dlg._worker)
        self.assertFalse(win._maintenance_timer.isActive())
        self.assertFalse(win._notify_timer.isActive())
        other = ui.MainWindow(str(self.path))
        self.addCleanup(other.deleteLater)
        self.addCleanup(other.close)
        self.assertEqual(set(other._pending), set(win._pending))
        self.assertEqual(len(other.event_store.tail()), 1)

    @patch.object(QApplication, 'quit')
    def test_tray_close_only_hides_but_exit_honours_bench_timeout(self, quit_app):
        win = self.win
        win.show()
        dlg = self.bench()
        thread = dlg._worker
        win.tray = Mock()
        self.assertFalse(win.close())
        self.assertFalse(win.isVisible())
        self.assertTrue(thread.isRunning())
        self.assertTrue(win._maintenance_timer.isActive())
        with patch.object(thread, 'wait', return_value=False):
            win._quit()
        quit_app.assert_not_called()
        self.assertIs(thread, dlg._worker)
        self.assertTrue(win.isVisible())
        self.assertFalse(win.notifier.webhook._closed)
        win._quit()
        quit_app.assert_called_once()
        self.assertIsNone(dlg._worker)
        self.assertFalse(dlg._timer.isActive() or dlg._preview_timer.isActive())
        win.tray.hide.assert_called_once()
        win.tray = None

    @patch.object(QApplication, 'quit')
    def test_prefetch_must_release_and_warmup_must_end_before_exit(self, quit_app):
        win = self.win
        win.show()
        src = Mock()
        src.stop.side_effect = [False, True]
        win._prefetch._pending = src
        warm = win._ocr_warm_thread = Mock()
        warm.is_alive.return_value = True
        self.assertFalse(win.close())
        self.assertIs(win._prefetch._pending, src)
        self.assertFalse(win.close())
        warm.join.assert_called_once()
        self.assertTrue(win.isVisible())
        self.assertTrue(win._maintenance_timer.isActive())
        self.assertFalse(win.notifier.webhook._closed)
        quit_app.assert_not_called()
        warm.is_alive.return_value = False
        self.assertTrue(win.close())
        quit_app.assert_called_once()

    @patch.object(QApplication, 'quit')
    def test_worker_timeout_and_device_refusal_cannot_start_another_preview(self, quit_app):
        win = self.win
        win.show()
        worker = win.worker = Mock()
        src = win.source = Mock()
        worker.wait.side_effect = [False, True]
        src.stop.side_effect = [False, True]
        self.assertFalse(win.close())
        self.assertIs(win.worker, worker)
        worker.terminate.assert_not_called()
        src.stop.assert_not_called()
        self.assertFalse(win.close())
        self.assertIs(win.source, src)
        self.assertIn('停止中', win.status_left.text())
        self.assertFalse(win.btn_start.isEnabled() or win.act_tray_start.isEnabled())
        self.assertTrue(win.btn_stop.isEnabled())
        with patch.object(ui, 'can_prefetch', return_value=True), patch.object(win._prefetch, 'grab') as grab:
            win._auto_preview(force=True)
            quit_app.assert_not_called()
            self.assertTrue(win.close())
            win._auto_preview(force=True)
            grab.assert_not_called()
        quit_app.assert_called_once()
        self.assertIsNone(win.source)

    @patch.object(QApplication, 'quit')
    def test_final_notification_count_is_local_and_not_requeued(self, quit_app):
        win = self.win
        with patch.object(win.notifier.webhook, 'stop', return_value=2) as stop:
            win._quit()
        quit_app.assert_called_once()
        stop.assert_called_once()
        self.notify.assert_not_called()
        event, = win.event_store.tail()
        self.assertEqual(event['level'], '警告')
        self.assertIn('2 条', event['text'])

    def test_stop_delivers_queued_alarm_once_before_another_session(self):
        win = self.win
        win.worker = old = ui.MonitorWorker({})
        win._connect_worker()
        release = Event()

        def emit_during_stop():
            if release.wait(2):
                old.event_ready.emit(alarm())

        with patch.object(old, '_run_live', emit_during_stop), patch.object(old, 'stop', release.set):
            old.start()
            win.stop()
        self.assertEqual(len(win._pending), 1)
        win.worker = ui.MonitorWorker({})
        win._connect_worker()
        old.event_ready.emit(alarm())
        win.worker.event_ready.emit(alarm())
        self.app.processEvents()
        self.assertEqual(len(win._pending), 2)
        self.assertEqual(len(win.event_store.tail()), 2)
        self.assertEqual(self.notify.call_count, 2)

    def test_failed_live_worker_releases_source_and_can_restart(self):
        win = self.win
        win.cfg['tasks'] = [config.make_task('t1', '模拟', [0, 0, 1, 1], scope='video')]
        first, second = Mock(), Mock()
        first.describe.return_value = second.describe.return_value = 'fixture'
        with patch.object(ui, 'create_source', side_effect=[first, second]), \
                patch.object(ui.MonitorWorker, '_run_live', side_effect=[RuntimeError('模拟故障'), None]):
            win.btn_start.click()
            self.assertTrue(win.worker.wait(2000))
            self.app.processEvents()
            first.stop.assert_called_once()
            self.assertIsNone(win.worker)
            self.assertIsNone(win.source)
            self.assertFalse(win._tick.isActive())
            self.assertIn('异常停止', win.status_left.text())
            self.assertTrue(win.btn_start.isEnabled() and win.act_tray_start.isEnabled())
            win.btn_start.click()
            second.start.assert_called_once()
            win.btn_stop.click()
            self.app.processEvents()
            second.stop.assert_called_once()
            self.assertIsNone(win.worker)
            self.assertIn('已停止', win.status_left.text())

    def test_hidden_replay_end_releases_thread_and_reenables_controls(self):
        win = self.win
        win.worker = worker = ui.MonitorWorker({}, replay={'path': 'unused'})
        win._connect_worker()
        win.btn_start.setEnabled(False)
        win.act_tray_start.setEnabled(False)
        win.playbar.show()
        with patch.object(worker, '_run_replay'):
            worker.start()
            self.assertTrue(worker.wait(2000))
        self.app.processEvents()
        self.assertIsNone(win.worker)
        self.assertTrue(win.btn_start.isEnabled() and win.act_tray_start.isEnabled())
        self.assertFalse(win.btn_stop.isEnabled() or win.act_tray_stop.isEnabled())
        self.assertTrue(win._replay_ended)
        with patch.object(win, 'start') as start:
            win._toggle_play()
            start.assert_called_once()
