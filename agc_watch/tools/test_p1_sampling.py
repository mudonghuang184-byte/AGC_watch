"""Independent task deadlines, original-scale stacking and fault isolation."""
import unittest
from copy import deepcopy
from unittest.mock import patch

import numpy as np

from agc_watch.config import make_task
from agc_watch.runner import Monitor


class SamplingTest(unittest.TestCase):
    def setUp(self):
        self.frame = np.full((32, 160, 3), 60, dtype=np.uint8)
        self.cfg = {'tasks': [make_task(tid, tid, [0, 0, 1, 1],
                                      {'freeze': {'on': True, 'D': 121, 'ocr_text': False}},
                                      T_s=period)
                              for tid, period in [('fast', 10), ('slow', 59)]]}
        self.monitor = Monitor(self.cfg)

    def test_independent_deadlines_and_recent_stack(self):
        times = []
        for i in range(1801):
            res = self.monitor.offer(self.frame, i / 10)
            if res and 'slow' in res['sampled']:
                times.append(res['t'])
        self.assertEqual(times, [0, 59, 118, 177])
        self.assertEqual(len(self.monitor.stack._buf), 5)
        self.assertEqual(self.monitor.stack.median_crop([0, 0, 1, 1]).shape, self.frame.shape)

    def test_missing_frame_does_not_shift_all_later_deadlines(self):
        for now in (0, 10.2, 20.1, 30, 58.99, 59, 120):
            self.assertTrue(self.monitor.offer(self.frame, now))
        self.assertEqual(self.monitor.tasks[1].next_sample, 177)
        self.assertIsNone(self.monitor.offer(self.frame, 120.5))

    def test_rename_and_other_task_edit_preserve_freeze(self):
        self.monitor.offer(self.frame, 0)
        new = deepcopy(self.cfg)
        new['tasks'][0].update(name='new', cooldown=120)
        new['tasks'][1]['rect'][2] = 0.5
        self.assertEqual(self.monitor.reconfigure(new), {'slow'})
        result = self.monitor.offer(self.frame, 10)
        self.assertEqual(result['tasks']['fast']['silence'], 10)
        self.assertEqual(result['tasks']['fast']['name'], 'new')
        self.assertEqual(result['tasks']['slow']['silence'], 0)

    def test_bad_task_does_not_stop_others_or_flood(self):
        bad = self.monitor.tasks[0].judges['freeze']
        with patch.object(bad, 'update', side_effect=ValueError('error')):
            a = self.monitor.offer(self.frame, 0)
            b = self.monitor.offer(self.frame, 10)
        self.assertEqual([e['level'] for e in a['events']], ['警告'])
        self.assertIsNone(a['tasks']['fast']['healthy'])
        self.assertEqual(a['sampled'], {'slow'})
        self.assertEqual(b['events'], [])
        self.assertEqual(self.monitor.offer(self.frame, 20)['sampled'], {'fast'})
