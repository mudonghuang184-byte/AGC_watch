# -*- coding: utf-8 -*-
"""首拍与 OCR 失效回归：只用合成帧、内存任务和本地假引擎。"""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.vision import appearance, ocr
from agc_watch.vision.text import ST_UNAVAILABLE


FRAME = np.zeros((80, 160, 3), np.uint8)
FRAME[20:60, 60:100, 1] = 240


def monitor(kind='text', **options):
    if kind == 'text':
        options.update(mode='ocr', keyword='TRIP')
    task = make_task('a', '测试区域', [0, 0, 1, 1], {kind: dict(on=True, **options)},
                     cooldown=60, T_s=10)
    return Monitor({'tasks': [task]})


def levels(result):
    return [e['level'] for e in result['events']]


class JudgeTests(unittest.TestCase):
    def setUp(self):
        self.engine = Mock(return_value=('TRIP', 0.0))
        backend = patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr',
                                 _ENGINE=self.engine, _NOTE='测试引擎')
        backend.start()
        self.addCleanup(backend.stop)

    def test_first_hit_and_repeat(self):
        m = monitor()
        events = [e for t in range(0, 61, 10) for e in m.step(FRAME, t)['events']]
        self.assertEqual([(e['ts'], e['repeat']) for e in events], [(0, False), (60, True)])

    def test_one_sample_hit(self):
        m = monitor()
        self.assertEqual(levels(m.step(FRAME, 0)), ['严重'])
        self.engine.return_value = ('', 0.0)
        self.assertEqual(levels(m.step(FRAME, 10)), ['恢复'])
        self.assertEqual(levels(m.step(FRAME, 20)), [])

    def test_reconnect_preserves_first_alarm_and_cooldown(self):
        m = monitor()
        self.assertEqual(levels(m.step(FRAME, 0)), ['严重'])
        m.reset_evidence()
        self.assertEqual(levels(m.step(FRAME, 30)), [])
        self.assertTrue(m.step(FRAME, 60)['events'][0]['repeat'])
        m.reset_evidence()
        self.engine.return_value = ('OK', 0.0)
        self.assertEqual(levels(m.step(FRAME, 100)), [])
        self.assertEqual(levels(m.step(FRAME, 110)), ['恢复'])

    def test_missing_baseline_warns_once(self):
        m = monitor('state', mode='appear')
        self.assertEqual(levels(m.step(FRAME, 0)), ['警告'])
        self.assertFalse(any(m.step(FRAME, t)['events'] for t in range(10, 121, 10)))

    def test_all_routes_fail_between_hits(self):
        m = monitor()
        self.assertEqual(levels(m.step(FRAME, 0)), ['严重'])
        self.engine.side_effect = RuntimeError()
        bad = m.step(FRAME, 10)
        self.assertEqual(levels(bad), ['警告'])
        self.assertIsNone(bad['tasks']['a']['healthy'])
        self.assertEqual(bad['tasks']['a']['state'], ST_UNAVAILABLE)
        self.assertEqual(levels(m.step(FRAME, 20)), [])
        self.engine.side_effect = None
        same = m.step(FRAME, 30)
        self.assertFalse(same['tasks']['a']['alarm'])
        self.assertEqual(levels(same), [])
        self.assertTrue(m.step(FRAME, 60)['events'][0]['repeat'])
        self.engine.return_value = ('OK', 0.0)
        self.assertEqual(levels(m.step(FRAME, 70)), ['恢复'])

    def test_mixed_routes_accept_hit_and_valid_blank(self):
        m = monitor()
        self.engine.side_effect = [ValueError('原图失败'), ('TRIP', 0.0)]
        self.assertEqual(levels(m.step(FRAME, 0)), ['严重'])
        self.engine.side_effect = [ValueError('原图失败'), ('', 0.0), ('', 0.0)]
        self.assertEqual(levels(m.step(FRAME, 10)), ['恢复'])
        self.assertEqual(m.tasks[0].judges['text']._last_report['valid_routes'], 2)

    def test_no_backend_or_no_budget_is_not_a_negative(self):
        m = monitor()
        with patch.object(ocr, '_ENGINE', None):
            self.assertEqual(levels(m.step(FRAME, 0)), ['警告'])
        with patch.object(ocr, '_OCR_BUDGET_S', -1):
            self.assertIsNone(m.step(FRAME, 10)['tasks']['a']['healthy'])
        self.engine.return_value = ('', 0.0)
        self.assertEqual(levels(m.step(FRAME, 20)), [])

    def test_rapidocr_batch_and_single_line_failure(self):
        self.engine.recognize_txt.side_effect = RuntimeError('批处理失败')
        self.engine.side_effect = RuntimeError('单行失败')
        fake = SimpleNamespace(RapidOCR=Mock(return_value=self.engine))
        with patch.dict(sys.modules, rapidocr=fake):
            ocr._ENGINE = ocr._load_rapidocr()
        result = monitor().step(FRAME, 0)
        self.assertEqual(levels(result), ['警告'])
        self.assertIn('单行失败', result['tasks']['a']['detail'])

    def test_partial_result_can_confirm_hit_but_not_recovery(self):
        m = monitor()
        self.engine.return_value = ('TRIP', 0.0, '部分行未完成')
        self.assertEqual(levels(m.step(FRAME, 0)), ['严重'])
        self.engine.return_value = ('OK', 0.0, '部分行未完成')
        self.assertEqual(levels(m.step(FRAME, 10)), ['警告'])
        self.assertEqual(ocr.recognize_ex(FRAME)['text'], '')
        self.engine.return_value = ('OK', 0.0)
        self.assertEqual(levels(m.step(FRAME, 20)), ['恢复'])

    def test_windows_without_language_has_no_engine(self):
        engine = Mock()
        engine.try_create_from_language.return_value = None
        engine.try_create_from_user_profile_languages.return_value = None
        modules = {'winrt.windows.media.ocr': SimpleNamespace(OcrEngine=engine),
                   'winrt.windows.globalization': SimpleNamespace(Language=str)}
        with patch.dict(sys.modules, modules):
            self.assertIsNone(ocr._load_winocr())
        self.assertIn('语言包', ocr._NOTE)

    def test_state_hint_failure_holds_alarm_and_visual_change_still_counts(self):
        m = monitor('state', mode='appear', D=10, base=appearance.fingerprint(FRAME),
                    hint_keyword='TRIP')
        self.assertEqual(levels(m.step(FRAME, 0)), [])  # 状态判据自行预热
        self.assertEqual(levels(m.step(FRAME, 10)), ['严重'])
        self.engine.side_effect = RuntimeError('识别失败')
        bad = m.step(FRAME, 20)
        self.assertIsNone(bad['tasks']['a']['healthy'])
        self.assertEqual(levels(bad), ['警告'])
        red = FRAME[:, :, [0, 2, 1]].copy()
        self.assertIs(m.step(red, 30)['tasks']['a']['healthy'], False)
        self.engine.side_effect = None
        self.engine.return_value = ('OK', 0.0)
        self.assertEqual(levels(m.step(FRAME, 40)), ['恢复'])


if __name__ == '__main__':
    unittest.main()
