"""Evidence writer integration: local fixtures and synthetic frames, no devices."""

import os
import unittest
from contextlib import chdir
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import cv2
import numpy as np

from agc_watch import app
from agc_watch.config import DEFAULT_CONFIG, make_task, save_config
from agc_watch.ui import test_dialog as bench, worker


class EvidenceWriterTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.shots = self.root / 'shots'
        self.logs = self.root / 'journal'
        self.cfg = deepcopy(DEFAULT_CONFIG)
        self.cfg['store'].update(dir=str(self.shots), log_dir=str(self.logs), save_snapshot=True)
        self.task = make_task('t1', 'private_task', [0.25, 0.25, 0.5, 0.5],
                              {'freeze': {'on': True, 'ocr_text': False}}, T_s=10, scope='video')
        self.cfg['tasks'] = [self.task]
        self.event = dict(level='严重', task_id='t1', task=self.task['name'], kind='text',
                          text='alarm', ts=0, shot='')
        self.frame = np.zeros((80, 160, 3), np.uint8)
        self.frame[20:60, 40:120] = 200
        self.dlg = Mock(_quiet_until=0)
        self.dlg.main.cfg = self.cfg
        self.dlg.main.event_store.snap_dir = self.shots
        self.dlg.main.event_store.log_dir = self.logs
        self.dlg._snapshot = bench.TestDialog._snapshot.__get__(self.dlg)

    def write_all(self):
        live = worker.MonitorWorker(self.cfg)
        alarms, errors = [], []
        live.event_ready.connect(alarms.append)
        live.failed.connect(errors.append)
        monitor = Mock()
        monitor.offer.return_value = dict(sampled=set(), tasks={}, events=[dict(self.event)])
        live._judge(monitor, self.frame, 0, self.cfg)
        alarm, = alarms
        result = dict(tasks={'t1': self.task}, events=[dict(self.event)])
        bench.TestDialog._apply_result(self.dlg, result, self.frame, 1)
        self.dlg._push_event.assert_called_once()
        with patch.object(app, 'log') as log:
            app._print_events([self.event], self.frame, None, self.cfg)
        self.assertIn('alarm', log.call_args.args[0])
        return alarm, result['events'][0], errors, [c.args[0] for c in log.call_args_list]

    def test_three_writers_same_second_native_roi_and_id_only(self):
        with patch('agc_watch.evidence.time.strftime', return_value='20261214_120000'):
            live, test, errors, _ = self.write_all()
        self.assertEqual(errors, [])
        shots = list(self.shots.rglob('*.jpg'))
        self.assertEqual(len(shots), 3)
        self.assertIn(Path(live['shot']), shots)
        self.assertIn(Path(test['shot']), shots)
        self.assertEqual(Path(test['shot']).parent, self.shots / 'testbench')
        self.assertEqual(Path(live['shot']).parent, self.shots)
        self.assertTrue(Path(test['shot']).name.startswith('TB_'))
        for path in shots:
            self.assertNotIn(self.task['name'], path.name)
            self.assertIn('t1', path.name)
            image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
            np.testing.assert_array_equal(image, self.frame[20:60, 40:120])

    def test_overlapping_log_dir_blocks_all_writes_but_not_alarm(self):
        self.cfg['store']['log_dir'] = str(self.shots)
        self.dlg.main.event_store.log_dir = self.shots
        live, test, errors, messages = self.write_all()
        self.assertFalse(self.shots.exists())
        self.assertEqual((live['shot'], test['shot']), ('', ''))
        for msg in (errors[0], test['text'], messages[0]):
            self.assertIn('日志', msg)
            self.assertNotIn(str(self.root), msg)

    def test_bench_open_only_checked_files(self):
        path = self.dlg._snapshot(self.frame[20:60, 40:120], 't1')
        data = self.dlg.event_tbl.item.return_value.data
        with patch.object(os, 'startfile', create=True) as start:
            data.return_value = str(self.root / Path(path).name)
            bench.TestDialog._open_event_shot(self.dlg, 0, 0)
            self.dlg._note_state.assert_called_once()
            start.assert_not_called()
            data.return_value = path
            bench.TestDialog._open_event_shot(self.dlg, 0, 0)
            start.assert_called_once_with(path)
            start.side_effect = OSError('private_path')
            bench.TestDialog._open_event_shot(self.dlg, 0, 0)
            self.assertNotIn('private_path', self.dlg._note_state.call_args.args[0])

    def test_cli_default_and_explicit_directories(self):
        path = self.root / 'test.json'
        self.cfg['store'].update(dir='shots', log_dir='journal')
        save_config(self.cfg, path)
        args = ['--config', str(path), '--replay', 'fixture.mp4']
        cwd = self.root / 'other'
        cwd.mkdir()
        with chdir(cwd), patch.object(app, 'ReplaySource') as rp, patch.object(app, 'log'):
            rp.return_value.frames.return_value = [(t, self.frame) for t in range(0, 141, 10)]
            self.assertEqual(app.main(args), 0)
            self.assertEqual(app.main(args + ['--events', 'explicit']), 0)
        self.assertFalse((cwd / 'shots').exists())
        for folder in (self.shots, cwd / 'explicit'):
            self.assertEqual(len(list(folder.glob('*.jpg'))), 1)

    def test_csv_only_creates_new_csv_and_releases_replay_on_conflict(self):
        args = Mock(replay='fixture.mp4', verbose=False)
        with patch.object(app, 'ReplaySource') as rp, patch.object(app, 'log') as log:
            for name in ('shot.jpg', 'AGC-2026-12-14.log', 'shot.jpg:stream.csv'):
                args.csv = str(self.root / name)
                self.assertNotEqual(app.run_replay(args, self.cfg), 0)
            rp.assert_not_called()
            rp.return_value.frames.return_value = []
            csv = self.root / 'report.csv'
            args.csv = str(csv)
            self.assertEqual(app.run_replay(args, self.cfg), 0)
            self.assertTrue(csv.read_text(encoding='utf8').startswith('t,task,check'))
            csv.write_bytes(b'prior')
            self.assertNotEqual(app.run_replay(args, self.cfg), 0)
            self.assertEqual(csv.read_bytes(), b'prior')
            rp.return_value.close.assert_called_once()
            self.assertIn('新建', log.call_args.args[0])
