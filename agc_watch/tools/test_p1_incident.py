"""P1-G: monitor-generated incident IDs, using only synthetic frames."""

import unittest
from copy import deepcopy
from unittest.mock import Mock, patch
from uuid import UUID

import numpy as np

from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.vision import ocr


FRAME = np.zeros((48, 100, 3), np.uint8)
FRAME[:, :50] = 255


def task(tid):
    return make_task(tid, 'same', [0, 0, 1, 1],
                     {'freeze': dict(on=True, D=121, ocr_text=False)},
                     T_s=10, cooldown=60, scope='desk')


class IncidentTests(unittest.TestCase):
    def test_repeats_rename_recovery_and_new_freeze(self):
        m = Monitor({'tasks': [task('a')]})
        events = []
        for sec in range(0, 451, 10):
            if sec == 200:
                cfg = deepcopy(m.cfg)
                cfg['tasks'][0]['name'] = 'new'
                m.reconfigure(cfg)
            events.extend(m.offer(FRAME if sec < 320 else 255 - FRAME, sec)['events'])
        self.assertEqual([ev['action'] for ev in events],
                         ['open', 'repeat', 'repeat', 'repeat', 'recover', 'open'])
        self.assertEqual([ev['task'] for ev in events[:3]], ['same', 'same', 'new'])
        self.assertEqual(len({ev['text'] for ev in events[:4]}), 4)
        self.assertEqual({ev['scope'] for ev in events}, {'desk'})
        first = events[0]['incident']
        self.assertEqual(UUID(hex=first).version, 4)
        self.assertEqual({ev['incident'] for ev in events[:-1]}, {first})
        self.assertNotEqual(events[-1]['incident'], first)

    def test_reset_and_ocr_failure_keep_incident(self):
        a = task('a')
        a['checks']['text'].update(on=True, mode='ocr', keyword='TRIP')
        m = Monitor({'tasks': [a]})
        engine = Mock(return_value=('TRIP', 0.0))
        with patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr', _ENGINE=engine):
            first, = m.offer(FRAME, 0)['events']
            engine.side_effect = RuntimeError()
            warning, = m.offer(FRAME, 10)['events']
            self.assertEqual(warning['level'], '警告')
            self.assertNotIn('incident', warning)
            m.reset_evidence()
            engine.side_effect = None
            repeat, = m.offer(FRAME, 60)['events']
            engine.return_value = ('OK', 0.0)
            recovery, = m.offer(FRAME, 70)['events']
        self.assertEqual((repeat['action'], recovery['action']), ('repeat', 'recover'))
        self.assertEqual(first['incident'], repeat['incident'])
        self.assertEqual(first['incident'], recovery['incident'])

    def test_same_named_tasks_and_different_checks_are_independent(self):
        a = task('a')
        a['checks']['text'].update(on=True, mode='ocr', keyword='TRIP')
        m = Monitor({'tasks': [a, task('b')]})
        with patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr',
                            _ENGINE=Mock(return_value=('TRIP', 0.0))):
            opened = [e for t in range(0, 131, 10) for e in m.offer(FRAME, t)['events']
                      if e['action'] == 'open']
        self.assertEqual({(e['task_id'], e['kind']) for e in opened},
                         {('a', 'text'), ('a', 'freeze'), ('b', 'freeze')})
        self.assertEqual(len({e['incident'] for e in opened}), 3)

    def test_blocked_warning_and_recovery_are_not_serious_incidents(self):
        m = Monitor({'tasks': [task('a')]})
        m.offer(FRAME, 0)
        warning, = m.offer(np.zeros_like(FRAME), 10)['events']
        recovery, = m.offer(FRAME, 20)['events']
        self.assertEqual((warning['level'], recovery['level']), ('警告', '恢复'))
        for ev in (warning, recovery):
            self.assertNotIn('incident', ev)
            self.assertNotIn('action', ev)

    def test_occlusion_during_freeze_does_not_end_the_incident(self):
        m = Monitor({'tasks': [task('a')]})
        first, = [e for t in range(0, 131, 10) for e in m.offer(FRAME, t)['events']]
        self.assertEqual(m.offer(np.zeros_like(FRAME), 140)['events'], [])
        self.assertEqual(m.offer(255 - FRAME, 150)['events'], [])  # 仅亮度突变
        recovered, = m.offer(FRAME, 160)['events']
        self.assertEqual(recovered['action'], 'recover')
        self.assertEqual(recovered['incident'], first['incident'])
