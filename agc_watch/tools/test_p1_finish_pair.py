"""原尺度冻结对比图：合成帧、真实采样调度和内存写图替身。"""

import unittest
from copy import deepcopy
from datetime import datetime
from unittest.mock import Mock, patch

import numpy as np

from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.ui.worker import MonitorWorker
from agc_watch.vision import pairshot


class FreezePairTest(unittest.TestCase):
    def setUp(self):
        self.cfg = {'tasks': [
            make_task(tid, tid, rect, {'freeze': dict(on=True, D=delay, ocr_text=False)},
                      T_s=period)
            for tid, rect, period, delay in (
                ('fast', [0, 0, 0.5, 0.5], 10, 121),
                ('slow', [0.5, 0.5, 0.5, 0.5], 59, 177))],
            'store': {'save_snapshot': True}}
        self.monitor = Monitor(self.cfg)
        self.worker = MonitorWorker(self.cfg)
        self.worker._save_img = Mock(return_value='fixture.jpg')
        self.events = []
        self.worker.event_ready.connect(self.events.append)
        self.wall = datetime(2026, 1, 2, 23, 59).timestamp()
        self.raw = np.full((120, 400, 3), 220, np.uint8)
        self.raw[:60, :200] = 40
        self.raw[60:, 200:] = 180
        self.enterContext(patch.object(pairshot, '_draw_labels', side_effect=lambda img, _: img))

    def step(self, sec):
        # 复用源缓冲，并让每个区域只改变一个像素，用它验证实际帧号。
        self.raw[20, 40] = self.raw[80, 240] = sec
        return self.worker._judge(self.monitor, self.raw, sec, self.cfg, wall=self.wall + sec)

    def test_10_and_59_second_tasks_pair_their_own_samples_across_midnight(self):
        with patch.object(pairshot, 'make_pair', wraps=pairshot.make_pair) as pairs:
            for sec in range(237):
                self.step(sec)
        self.assertEqual([e['ts'] - self.wall for e in self.events], [121, 177])
        expected = [('fast', 120, 130, 40), ('slow', 177, 236, 180)]
        self.assertEqual(pairs.call_count, 2)
        self.assertEqual(self.worker._save_img.call_count, 2)
        for i, (tid, prev, cur, base) in enumerate(expected):
            img, tag, _ = self.worker._save_img.call_args_list[i].args
            self.assertEqual(tag, tid)
            self.assertEqual(img.shape, (60 + pairshot.BAR_H, 400 + pairshot.GAP, 3))
            for col, sec in ((0, prev), (200 + pairshot.GAP, cur)):
                self.assertEqual(img[pairshot.BAR_H + 20, col + 40, 0], sec)
                self.assertEqual(img[pairshot.BAR_H + 10, col + 10, 0], base)
            labels = pairs.call_args_list[i].kwargs
            for field, sec in (('prev_time', prev), ('cur_time', cur)):
                self.assertEqual(labels[field], datetime.fromtimestamp(self.wall + sec).strftime('%H:%M:%S'))
            saved, _ = self.worker._prev_rois[tid]
            self.assertEqual(saved.shape, (60, 200, 3))
            self.assertFalse(np.shares_memory(saved, self.raw))

    def test_changed_region_and_disconnect_invalidate_only_relevant_samples(self):
        self.step(0)
        slow = self.worker._prev_rois['slow']
        self.cfg = deepcopy(self.cfg)
        self.cfg['tasks'][0]['rect'] = [0, 0.5, 0.5, 0.5]
        self.cfg['tasks'][1]['name'] = '改名'
        self.worker._reconfigure(self.monitor, self.cfg)
        self.assertEqual(set(self.worker._prev_rois), {'slow'})
        self.step(1)
        self.assertIs(self.worker._prev_rois['slow'], slow)
        self.assertTrue(np.all(self.worker._prev_rois['fast'][0] == 220))
        self.worker._device_event('无画面')
        self.assertFalse(self.worker._prev_rois)

    def test_disabling_snapshots_between_samples_clears_cached_pixels(self):
        self.step(0)
        self.step(10)
        self.cfg['store']['save_snapshot'] = False
        self.assertIsNone(self.step(11))
        self.assertFalse(self.worker._prev_rois)
        self.cfg['store']['save_snapshot'] = True
        self.step(130)
        img, tag, _ = self.worker._save_img.call_args.args
        self.assertEqual((tag, img.shape[1]), ('fast', 200))
        self.cfg['store']['save_snapshot'] = False
        self.step(236)
        self.worker._save_img.assert_called_once()
        self.assertEqual(self.events[-1]['task_id'], 'slow')
        self.assertEqual(self.events[-1]['shot'], '')
        self.assertFalse(self.worker._prev_rois)

    def test_resolution_change_does_not_rescale_a_stale_roi(self):
        self.step(0)
        with patch.object(pairshot.cv2, 'resize', side_effect=AssertionError('不应缩放')):
            image = self.worker._freeze_pair(self.raw[::2], self.cfg['tasks'][0]['rect'],
                                             {'task_id': 'fast'}, '00:01:00')
        self.assertEqual(image.shape, (30 + pairshot.BAR_H, 200, 3))

    def test_failed_copy_cannot_suppress_alarm_or_leave_an_old_pair(self):
        self.step(0)
        self.step(10)
        errors = []
        self.worker.failed.connect(errors.append)
        with patch('agc_watch.ui.worker.roi_mod.crop', side_effect=MemoryError()), \
                patch.object(self.monitor, 'offer', return_value={
                    'sampled': {'fast'}, 'tasks': {'fast': self.cfg['tasks'][0]},
                    'events': [dict(task_id='fast', kind='freeze', level='严重')]}):
            self.step(130)
        self.assertEqual(self.events[0]['level'], '严重')
        self.assertEqual(self.events[0]['shot'], '')
        self.assertTrue(errors)
        self.assertNotIn('fast', self.worker._prev_rois)
        self.assertIn('slow', self.worker._prev_rois)
