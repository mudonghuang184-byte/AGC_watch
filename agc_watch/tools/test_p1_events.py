"""Event routing and GUI lifecycle with synthetic inputs only."""

import time
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np

from agc_watch.alarm.notify import Notifier
from agc_watch.store import EventStore
from agc_watch.ui.main_window import MainWindow
from agc_watch.ui.prefetch import FramePrefetch, supports
from agc_watch.ui.worker import MonitorWorker


class EventRoutingTest(unittest.TestCase):
    def test_repush_is_independent_of_popup(self):
        for popup in (False, True):
            for push in (False, True):
                with self.subTest(popup=popup, push=push):
                    win = Mock(cfg={'notify': {'repopup': popup, 'repeat_push': push}})
                    win.notifier = Notifier(win.cfg)
                    with patch.object(win.notifier.webhook, 'send') as send:
                        MainWindow.on_event(win, dict(level='严重', repeat=True, text='test'))
                        self.assertEqual(win._alarm.call_count, int(popup))
                        self.assertEqual(send.call_count, int(push))
                        win._pending_add.assert_called_once()

    def test_replay_is_local_even_after_reload(self):
        cfg = {'store': {'save_snapshot': False}}
        w = MonitorWorker(cfg, replay={'path': 'fixture'})
        events = []
        w.event_ready.connect(events.append)
        m = Mock()
        frame = np.zeros((40, 100, 3), np.uint8)
        start = time.time()
        for sec in (0, 60):
            ev = dict(level='严重', kind='text', task='A', task_id='a', text='test', ts=sec)
            m.offer.return_value = dict(sampled=set(), tasks={}, events=[ev])
            w._judge(m, frame, sec, cfg)
        self.assertEqual([e['media_t'] for e in events], ['0.000', '60.000'])
        with TemporaryDirectory() as tmp:
            win = Mock(event_store=EventStore(tmp))
            win._record.side_effect = win.event_store.append
            for e in events:
                self.assertGreaterEqual(e['ts'], start)
                MainWindow.on_event(win, e)
            win.notifier.notify.assert_not_called()
            win._alarm.assert_not_called()
            win._pending_add.assert_not_called()
            rows = win.event_store.tail()
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[-1]['scope_label'], '回放演练')
            self.assertIn('60.000', rows[-1]['text'])
            MainWindow._load_today_log(win)
            self.assertFalse(win._pending)
            win.event_store.append(dict(level='严重', task='B', text='live'))
            MainWindow._load_today_log(win)
            self.assertEqual(len(win._pending), 1)

    def test_replay_releases_decoder_on_end_and_error(self):
        for failure in (False, True):
            w = MonitorWorker({'tasks': []}, replay={'path': 'fixture'})
            errors = []
            w.failed.connect(errors.append)
            with patch('agc_watch.ui.worker.ReplaySource') as source:
                src = source.return_value
                src.duration = 10
                src.read_next.return_value = (None, 0)
                if failure:
                    src.read_next.side_effect = OSError()
                w.run()
                self.assertEqual(len(errors), int(failure))
                src.close.assert_called_once()

    def test_crop_or_write_error_never_saves_full_frame_or_drops_alarm(self):
        frame = np.zeros((40, 100, 3), np.uint8)
        cfg = {'tasks': [{'id': 'a', 'rect': [0, 0, 0.5, 0.5]}]}
        w = MonitorWorker(cfg)
        errors, events = [], []
        w.failed.connect(errors.append)
        w.event_ready.connect(events.append)
        m = Mock()
        for kind in ('text', 'freeze'):
            ev = dict(level='严重', task_id='a', kind=kind, ts=1)
            m.offer.return_value = dict(sampled=set(), tasks={}, events=[ev])
            with patch('agc_watch.ui.worker.roi_mod.crop', side_effect=ValueError()), \
                    patch.object(w, '_save_img') as save:
                w._judge(m, frame, 1, cfg)
                save.assert_not_called()
        m.offer.return_value['events'] = [dict(level='严重', task_id='a', kind='text', ts=2)]
        with patch.object(w, '_save_img', side_effect=PermissionError('fixture')) as save:
            w._judge(m, frame, 2, cfg)
            self.assertEqual(save.call_args.args[0].shape, (20, 50, 3))
        self.assertEqual([e['shot'] for e in events], ['', '', ''])
        self.assertEqual(len(errors), 3)
        self.assertNotIn('fixture', errors[-1])

    def test_timeout_does_not_drop_worker_or_reopen_device(self):
        win = Mock()
        worker, device = win.worker, win.source
        worker.wait.return_value = False
        self.assertIs(MainWindow.stop(win), False)
        self.assertIs(win.worker, worker)
        worker.terminate.assert_not_called()
        device.stop.assert_not_called()
        worker.wait.return_value = True
        device.stop.return_value = False
        self.assertIs(MainWindow.stop(win), False)
        self.assertIs(win.source, device)
        win.stop.return_value = False
        with patch('agc_watch.ui.main_window.create_source') as create:
            MainWindow.start(win)
            win.source = None
            win._prefetch.wait_idle.return_value = False
            with patch('agc_watch.ui.main_window.active_tasks', return_value=[{}]):
                MainWindow.start(win)
            create.assert_not_called()

    def test_lock_guards_direct_callbacks(self):
        win = Mock()
        win._is_locked.return_value = True
        rect = [0, 0, 1, 1]
        MainWindow._on_removed(win, 'a')
        MainWindow._on_roi_created(win, rect)
        MainWindow._on_roi_changed(win, 'a', rect)
        MainWindow._on_region_dragged(win, 'a', rect)
        self.assertEqual(win._toast.call_count, 4)
        win._save_cfg.assert_not_called()
        win._push_config.assert_not_called()

    def test_first_full_screen_task_uses_picked_frame_without_monitoring(self):
        cfg = {'tasks': [], 'source': {'type': 'screen', 'screen': {'mode': 'full'}}}
        win = Mock(cfg=cfg, worker=None, _last_qimage=None)
        win._context.return_value = 'desk_full'
        win._is_locked.return_value = win.preview.armed.return_value = False
        win._pick_regions.side_effect = lambda **kw: MainWindow._pick_regions(win, **kw)
        rect, img = [0, 0, 0.5, 0.5], object()
        with patch('agc_watch.ui.screen_pick.pick_screen_task') as pick, \
                patch('agc_watch.ui.main_window.QApplication'), \
                patch('agc_watch.ui.main_window.time.sleep'):
            pick.return_value = (None, img)
            MainWindow._hint_add(win)
            win._on_roi_created.assert_not_called()
            pick.return_value = (rect, img)
            MainWindow._hint_add(win)
        win.on_frame.assert_called_once_with(img)
        win._on_roi_created.assert_called_once_with(rect)
        self.assertEqual(cfg['source']['screen']['mode'], 'full')
        win.start.assert_not_called()

    def test_window_prefetch_requires_manual_request(self):
        cfg = {'source': {'type': 'screen', 'screen': {'mode': 'window'}}}
        self.assertFalse(supports(cfg))
        fetch = FramePrefetch()
        with patch('agc_watch.ui.prefetch.create_source') as factory:
            target = factory.return_value
            target._grab_window.return_value = np.zeros((50, 80, 3), np.uint8)
            target.note = ''
            self.assertTrue(fetch.grab(cfg))
            self.assertTrue(fetch.wait_idle())
            target._grab_window.assert_called_once()
            target.start.assert_not_called()
        cfg['source']['screen']['mode'] = 'full'
        self.assertFalse(fetch.grab(cfg))
