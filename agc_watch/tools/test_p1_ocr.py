# -*- coding: utf-8 -*-
"""原尺度 OCR、跨块匹配与状态否定词的离线回归。"""

import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np

from agc_watch.config import make_task
from agc_watch.runner import Monitor
from agc_watch.vision import appearance, ocr


def rapid_reader(engine):
    fake = SimpleNamespace(RapidOCR=Mock(return_value=engine))
    with patch.dict(sys.modules, rapidocr=fake), patch.object(ocr, '_NOTE', ''):
        return ocr._load_rapidocr()


class NativeScaleTests(unittest.TestCase):
    def test_large_input_preserves_dimensions_and_pixels(self):
        source = np.random.default_rng(42).integers(0, 256, (96, 3840, 3), dtype=np.uint8)
        for backend in ('rapidocr', 'winocr'):
            with patch.object(ocr, '_BACKEND', backend):
                np.testing.assert_array_equal(ocr._prepare(source),
                                              cv2.cvtColor(source, cv2.COLOR_BGR2GRAY))

    def assert_coverage(self, source, tiles):
        covered = np.zeros(source.shape[:2], bool)
        for tile in tiles:
            self.assertTrue(np.shares_memory(tile, source))
            y, dx = divmod(tile.ctypes.data - source.ctypes.data, source.strides[0])
            x = dx // source.strides[1]
            h, w = tile.shape[:2]
            covered[y:y + h, x:x + w] = True
        self.assertTrue(covered.all())

    def test_rapid_tiles_fit_rec_without_any_shrink(self):
        source = np.zeros((115, 3800, 3), np.uint8)
        engine = Mock()
        engine.recognize_txt.side_effect = lambda batch: SimpleNamespace(txts=[''] * len(batch))
        self.assertEqual(rapid_reader(engine)(source), ('', 0.0, ''))
        tiles = [tile for call in engine.recognize_txt.call_args_list for tile in call.args[0]]
        self.assert_coverage(source, tiles)
        for tile in tiles:
            h, w = tile.shape[:2]
            self.assertLessEqual(h, 48)
            self.assertLessEqual(w, h * 32)

    def test_windows_limit_uses_native_overlapping_tiles(self):
        source = np.zeros((73, 157, 3), np.uint8)
        engine = Mock(max_image_dimension=64)
        modules = {'winrt.windows.media.ocr': SimpleNamespace(OcrEngine=engine),
                   'winrt.windows.globalization': SimpleNamespace(Language=str)}
        with patch.dict(sys.modules, modules), patch.object(ocr, '_NOTE', ''), \
                patch.object(ocr, '_winocr_recognize', return_value=('OK', 0.0)) as read:
            self.assertFalse(ocr._load_winocr()(source)[2])
        tiles = [call.args[1] for call in read.call_args_list]
        self.assert_coverage(source, tiles)
        self.assertTrue(all(max(tile.shape[:2]) <= 64 for tile in tiles))

    def test_small_text_rows_are_not_silently_truncated(self):
        source = np.zeros((1080, 1920, 3), np.uint8)
        for i in range(25):
            source[20 * i:20 * i + 10, 100:105] = 255
        self.assertEqual(len(ocr._split_lines(source)), 25)

    def test_overlap_preserves_keyword_and_negative_prefix(self):
        source = np.zeros((24, 900, 3), np.uint8)
        engine = Mock()
        read = rapid_reader(engine)
        engine.recognize_txt.return_value = SimpleNamespace(txts=('事故总', '总动作'))
        self.assertEqual(read(source)[0], '事故总动作')
        engine.recognize_txt.return_value = SimpleNamespace(txts=('未闭', '闭锁'))
        self.assertFalse(ocr.match(read(source)[0], '闭锁', state_mode=True)[0])

    def test_budget_truncation_cannot_clear_an_alarm(self):
        frame = np.zeros((24, 2800, 3), np.uint8)
        clock = [0.0]
        engine = Mock()
        task = make_task('a', '测试', [0, 0, 1, 1],
                         {'text': dict(on=True, mode='ocr', keyword='TRIP')}, T_s=10)
        monitor = Monitor({'tasks': [task]})

        def slow_batch(batch):
            clock[0] += 3
            return SimpleNamespace(txts=['OK'] * len(batch))

        with patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr', _ENGINE=rapid_reader(engine),
                            _OCR_BUDGET_S=2), patch.object(ocr.time, 'perf_counter', lambda: clock[0]):
            engine.recognize_txt.side_effect = lambda b: SimpleNamespace(txts=['TRIP'] * len(b))
            self.assertEqual(monitor.step(frame, 0)['events'][0]['level'], '严重')
            engine.recognize_txt.side_effect = slow_batch
            result = monitor.step(frame, 10)
            self.assertIsNone(result['tasks']['a']['healthy'])
            self.assertEqual([e['level'] for e in result['events']], ['警告'])
            engine.recognize_txt.side_effect = lambda b: SimpleNamespace(txts=['OK'] * len(b))
            self.assertEqual(monitor.step(frame, 20)['events'][0]['level'], '恢复')


class StateWordTests(unittest.TestCase):
    def test_keyword_separators(self):
        self.assertEqual(ocr.keywords('  ｜，,、;； | '), [])
        self.assertEqual(ocr.keywords(' 退 出 ｜ 闭锁； '), ['退出', '闭锁'])

    def test_state_negation_does_not_change_plain_text_search(self):
        self.assertTrue(ocr.match('未闭锁', '闭锁')[0])
        for text, keyword in [('未 闭 锁', '闭锁'), ('未出现', '出现'), ('未腿出', '退出'),
                              ('无故障', '故障'), ('未出现故障', '故障'), ('已闭锁', '未闭锁'),
                              ('未事故总动作', '事故总动作')]:
            with self.subTest(text=text):
                self.assertFalse(ocr.match(text, keyword, state_mode=True)[0])
        for text, keyword in [('未闭锁，已闭锁', '闭锁'), ('未闭锁', '未闭锁'),
                              ('无故障，退出', '故障|退出'), ('无功故障', '故障')]:
            with self.subTest(text=text):
                self.assertTrue(ocr.match(text, keyword, state_mode=True)[0])

    def test_state_ranking_uses_same_semantics_as_final_match(self):
        engine = Mock(side_effect=[('未闭锁', 0), ('已退出', 0)])
        with patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr', _ENGINE=engine):
            rep = ocr.recognize_ex(np.zeros((40, 200, 3), np.uint8),
                                   keyword='闭锁|退出', state_mode=True)
        self.assertEqual(rep['text'], '已退出')

    def test_six_samples_per_phase(self):
        frame = np.zeros((80, 160, 3), np.uint8)
        frame[20:60, 60:100, 1] = 240
        state = dict(on=True, mode='appear', base=appearance.fingerprint(frame),
                     hint_keyword='闭锁', D=10)
        task = make_task('a', '测试', [0, 0, 1, 1], {'state': state}, T_s=10)
        monitor = Monitor({'tasks': [task]})
        engine = Mock()
        with patch.multiple(ocr, _TRIED=True, _BACKEND='rapidocr', _ENGINE=engine):
            for i, (text, expected) in enumerate([('未闭锁', []), ('闭锁', ['严重']),
                                                  (None, ['警告']), ('未闭锁', ['恢复'])]):
                engine.side_effect = RuntimeError('识别失败') if text is None else None
                engine.return_value = (text, 0)
                results = [monitor.step(frame, 60 * i + t) for t in range(0, 60, 10)]
                self.assertEqual([e['level'] for r in results for e in r['events']], expected)
                if text is None:
                    self.assertTrue(all(r['tasks']['a']['healthy'] is None for r in results))


if __name__ == '__main__':
    unittest.main()
