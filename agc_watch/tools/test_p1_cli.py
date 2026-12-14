"""CLI: temporary configs, simulated sources and synthetic native-resolution ROI."""

import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import cv2
import numpy as np

from agc_watch import app
from agc_watch.config import DEFAULT_CONFIG, config_lock, make_task, save_config


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'config.json'
        self.out = self.path.parent / 'events'
        self.args = ['--config', str(self.path), '--events', str(self.out)]
        self.cfg = deepcopy(DEFAULT_CONFIG)
        self.cfg['source']['type'] = 'screen'
        self.cfg['tasks'] = [make_task('t1', 'test', [0.25, 0.25, 0.5, 0.5],
                                      {'freeze': {'on': True, 'ocr_text': False}},
                                      scope='video', T_s=10)]
        self.frame = np.zeros((80, 160, 3), np.uint8)
        self.frame[20:60, 40:120] = 200
        self.event = dict(level='严重', task='test', task_id='t1', text='alarm', kind='freeze')

    def test_lock_precedes_read_and_initial_creation(self):
        with config_lock(self.path), patch.object(app, 'load_config') as load, \
                patch.object(app, 'run_live'), patch.object(app, 'log') as log:
            self.assertNotEqual(app.main(self.args), 0)
            load.assert_not_called()
            self.assertIn('正在使用', log.call_args.args[0])
        self.assertFalse(self.path.exists())

    def test_desktop_is_rejected_before_capture_but_replay_still_works(self):
        save_config(self.cfg, self.path)
        with patch.object(app, 'create_source') as source, patch.object(app, 'ReplaySource') as rp, \
                patch.object(app, 'log') as log:
            self.assertNotEqual(app.main(self.args), 0)
            self.assertIn('图形界面', log.call_args.args[0])
            rp.return_value.frames.return_value = [(t, self.frame) for t in range(0, 141, 10)]
            self.assertEqual(app.main(self.args + ['--replay', 'fixture.mp4']), 0)
            source.assert_not_called()
        shot, = self.out.glob('*.jpg')
        img = cv2.imdecode(np.fromfile(shot, np.uint8), cv2.IMREAD_COLOR)
        self.assertEqual(img.shape, (40, 80, 3))
        self.assertEqual(img.min(), 200)

    def test_only_first_alarm_and_warning_are_saved_when_enabled(self):
        ev = self.event
        events = [ev, dict(ev, repeat=True), dict(ev, level='恢复'), dict(ev, level='信息'),
                  dict(ev, level='警告'), dict(ev, level='警告', kind='device')]
        with patch.object(app, 'save_snapshot', return_value='x.jpg') as save, \
                patch.object(app, 'log') as log:
            self.cfg['store']['save_snapshot'] = False
            app._print_events(events, self.frame, self.out, self.cfg)
            save.assert_not_called()
            self.cfg['store']['save_snapshot'] = True
            app._print_events(events, self.frame, self.out, self.cfg)
            self.assertEqual(log.call_count, len(events) * 2)
            self.assertEqual(save.call_count, 2)
            for call in save.call_args_list:
                np.testing.assert_array_equal(call.args[0], self.frame[20:60, 40:120])

    def test_missing_task_crop_and_write_failure_keep_alarm_without_fallback(self):
        with patch.object(app, 'log') as log:
            with patch.object(app, 'save_snapshot') as save, \
                    patch.object(app.roi, 'crop', side_effect=ValueError()):
                events = [dict(self.event, task_id='missing'), self.event]
                app._print_events(events, self.frame, self.out, self.cfg)
                save.assert_not_called()
            self.out.touch()
            app._print_events([self.event], self.frame, self.out, self.cfg)
        messages = [c.args[0] for c in log.call_args_list]
        self.assertEqual(sum('未保存' in msg for msg in messages), 3)
        self.assertEqual(sum('alarm' in msg for msg in messages), 3)
