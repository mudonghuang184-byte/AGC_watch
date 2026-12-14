"""Same-frame OCR sharing and CLI scheduling, with synthetic inputs only."""
import csv
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import cv2
import numpy as np

from agc_watch import app
from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.vision import ocr


FRAME = np.full((40, 160, 3), 20, np.uint8)


def text_task(i, keyword='TRIP'):
    return make_task('t%d' % i, 'text', [0, 0, 1, 1],
                     {'text': dict(on=True, mode='ocr', keyword=keyword)}, T_s=10)


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock(return_value=('TRIP', 0))
        self.enterContext(patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr',
                                         _ENGINE=self.engine, _OCR_BUDGET_S=2))

    def test_ten_keywords_rank_separately_and_new_frame_rechecks(self):
        cfg = {'tasks': [text_task(0)] + [text_task(i, 'OTHER%d' % i) for i in range(1, 10)]}
        monitor = Monitor(cfg)
        first = monitor.offer(FRAME, 0)
        self.assertEqual(len(first['sampled']), 10)
        self.assertEqual([e['task_id'] for e in first['events']], ['t0'])
        self.assertEqual(self.engine.call_count, 3)  # 原图、二值化、反色
        self.engine.return_value = ('OK', 0)
        second = monitor.offer(FRAME, 10)
        self.assertEqual([e['level'] for e in second['events']], ['恢复'])
        self.assertEqual(self.engine.call_count, 6)
        self.assertTrue(all(v['healthy'] for v in second['tasks'].values()))

    def test_failed_and_partial_routes_are_not_cached(self):
        for failure in (RuntimeError('error'), ('', 0, 'partial')):
            monitor = Monitor({'tasks': [text_task(0), text_task(1)]})
            self.engine.side_effect = [failure] * 3 + [('TRIP', 0)]
            result = monitor.offer(FRAME, 0)
            self.assertEqual([e['level'] for e in result['events']], ['警告', '严重'])
            self.assertIsNone(result['tasks']['t0']['healthy'])
            self.assertFalse(result['tasks']['t1']['healthy'])

    def test_different_rects_are_independent(self):
        tasks = [text_task(0), text_task(1)]
        tasks[0]['rect'] = [0, 0, 0.5, 1]
        tasks[1]['rect'] = [0.5, 0, 0.5, 1]
        self.engine.side_effect = [('TRIP', 0)] + [('OK', 0)] * 3
        result = Monitor({'tasks': tasks}).offer(FRAME, 0)
        self.assertEqual([ev['task_id'] for ev in result['events']], ['t0'])
        self.assertTrue(result['tasks']['t1']['healthy'])

    def test_winocr_equal_display_angles_do_not_share_different_rotations(self):
        frame = np.zeros((46, 1800, 3), np.uint8)
        self.engine.side_effect = [('ALPHAXXX', 2.1), ('BRAVOYYY', 2.4),
                                   ('ALPHA123', 0), ('BRAVO123', 0)]

        def variants(img, full):
            return [('灰度', img, True), ('反色', 255 - img, True)]

        with patch.object(ocr, '_BACKEND', 'winocr'), patch.object(ocr, '_iter_variants', variants), \
                patch.object(ocr, '_rotate', wraps=ocr._rotate) as rotate, ocr.share_routes({}):
            first = ocr.recognize_ex(frame, keyword='ALPHA123')
            second = ocr.recognize_ex(frame, keyword='BRAVO123')
        self.assertEqual([c.args[1] for c in rotate.call_args_list], [-2.1, -2.4])
        self.assertEqual(first['variant'], second['variant'])
        self.assertEqual((first['text'], second['text']), ('ALPHA123', 'BRAVO123'))
        self.assertTrue(first['matched'] and second['matched'])
        self.assertEqual(self.engine.call_count, 4)

    def test_freeze_raw_and_text_median_use_different_pixels(self):
        freeze = make_task('a', 'freeze', [0, 0, 1, 1],
                           {'freeze': dict(on=True, ocr_text=True)}, T_s=10)
        m = Monitor({'tasks': [freeze, text_task(1)]})
        self.engine.return_value = ('NORMAL', 0)
        for t in (0, 9.8, 9.9):
            m.offer(FRAME, t)
        self.engine.reset_mock()
        self.engine.side_effect = lambda img: ('TRIP' if img[0, 0] == 20 else 'NORMAL', 0)
        result = m.offer(255 - FRAME, 10)
        self.assertEqual([ev['task_id'] for ev in result['events']], ['t1'])
        self.assertEqual([c.args[0][0, 0] for c in self.engine.call_args_list], [235, 20])


class CliScheduleTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {'source': {'type': 'usb'}, 'store': {'save_snapshot': False},
                    'tasks': [make_task('t%d' % p, 'test', [0, 0, 1, 1],
                                        {'freeze': dict(on=True, ocr_text=False)}, T_s=p)
                              for p in (10, 15, 59)]}
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        self.enterContext(patch.object(app, 'log'))

    def check_times(self, samples):
        for p in (10, 15, 59):
            self.assertEqual(samples['t%d' % p], list(range(0, 181, p)))

    def test_live_uses_fresh_frames_and_independent_deadlines(self):
        samples = {t['id']: [] for t in self.cfg['tasks']}
        monitor = Monitor(self.cfg)
        original = monitor.offer
        clock = Mock(wraps=time)
        clock.sleep = Mock()
        clock.monotonic.return_value = 0
        clock.time.side_effect = lambda: 1000 + clock.monotonic()

        def offer(frame, now, **kw):
            result = original(frame, now, **kw)
            if result:
                for tid in result['sampled']:
                    samples[tid].append(now)
            return result

        def frames():
            for i in range(1801):
                clock.monotonic.return_value = i / 10
                yield FRAME, clock.time(), i
            raise KeyboardInterrupt

        monitor.offer = offer
        with patch.object(app, 'Monitor', return_value=monitor), patch.object(app, 'time', clock), \
                patch('agc_watch.source.base.time', clock), patch.object(app, 'create_source') as src:
            src.return_value.start.return_value.read.side_effect = frames()
            self.assertEqual(app.run_live(Mock(verbose=False, events=None), self.cfg, self.root), 0)
        self.assertEqual(len(monitor.stack._buf), 5)
        self.check_times(samples)

    def test_replay_csv_only_contains_actual_samples_without_per_frame_seek(self):
        path = self.root / 'out.csv'
        args = Mock(replay='fixture', csv=str(path), events=None, verbose=False)
        with patch('agc_watch.source.replay.cv2.VideoCapture') as video:
            cap = video.return_value
            cap.get.side_effect = lambda k: 10 if k == cv2.CAP_PROP_FPS else 0
            cap.read.side_effect = [(True, FRAME)] * 1801 + [(False, None)]
            self.assertEqual(app.run_replay(args, self.cfg, self.root), 0)
            cap.set.assert_called_once_with(cv2.CAP_PROP_POS_FRAMES, 0)
            cap.release.assert_called_once()
        samples = {t['id']: [] for t in self.cfg['tasks']}
        with path.open(encoding='utf-8') as f:
            for row in csv.DictReader(f):
                samples[row['task']].append(float(row['t']))
        self.check_times(samples)
