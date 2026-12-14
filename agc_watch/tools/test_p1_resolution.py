# -*- coding: utf-8 -*-
"""非 OCR 判据原尺度回归；仅用合成像素。"""

import unittest
from unittest.mock import patch

import cv2
import numpy as np

from agc_watch.vision import appearance, blob, refcmp
from agc_watch.vision.freeze import FreezeJudge, ST_FROZEN, ST_MOVING, ST_WARMUP
from agc_watch.vision.text import ST_FOUND, ST_IDLE, TextJudge


class ResolutionTest(unittest.TestCase):
    def test_one_pixel_stripes_in_noncontiguous_roi(self):
        # 旧版压到 320x180 后两张都是同一块灰色，原图则每个像素都变了。
        frame = np.full((1080, 1950), 40, np.uint8)
        roi = frame[:, 10:1930]
        roi[:, ::2] = 200
        other = 240 - roi
        shrink = lambda a: cv2.resize(a, (320, 180), interpolation=cv2.INTER_AREA)
        np.testing.assert_array_equal(shrink(roi), shrink(other))
        j = FreezeJudge()
        with patch.object(cv2, 'resize', side_effect=AssertionError('不应缩放采样帧')):
            j.update(roi, 0)
            self.assertEqual(j._prev.shape, (1080, 1920))
            self.assertEqual(j._prev.nbytes, roi.size)
            roi[:] = other
            self.assertEqual(j.update(roi, 10)['ratio'], 1.0)
            resized = j.update(roi[1:, :], 180)
            self.assertEqual(resized['state'], ST_WARMUP)
            self.assertEqual(resized['silence'], 0)

    def test_same_source_thresholds(self):
        # 保持均值不变，钉住 T_pix 和 R_move 两个严格大于边界。
        a = np.full((180, 320), 100, np.uint8)
        for delta, count, state in ((12, 866, ST_FROZEN), (13, 864, ST_FROZEN),
                                    (13, 866, ST_MOVING)):
            b = a.copy()
            b.flat[:count:2] = 100 + delta
            b.flat[1:count:2] = 100 - delta
            for scale in (1, 6, 12):  # 同一素材：旧基准、1080p、4K
                with self.subTest(delta=delta, count=count, scale=scale):
                    first, last = [im.repeat(scale, axis=0).repeat(scale, axis=1)
                                   for im in (a, b)]
                    j = FreezeJudge(T_s=10, D=121)
                    j.update(first, 0)
                    j.update(first, 10)
                    verdict = j.update(last, 130)
                    self.assertEqual(verdict['state'], state)
                    self.assertEqual(verdict['ratio'], count / a.size if delta > 12 else 0)
                    self.assertEqual(j.update(last + 8, 140)['ratio'], 0)

    def test_last_pixel_4k_is_counted_once(self):
        gray = np.full((2160, 3840), 40, np.uint8)
        j = FreezeJudge()
        j.update(gray, 0)
        gray[-1, -1] = 255
        self.assertEqual(j.update(gray, 10)['ratio'], 1 / gray.size)

    def test_template_and_reference_follow_current_size(self):
        ref = np.full((270, 480, 3), 40, np.uint8)
        ref[30:160, 160:330] = (20, 210, 20)
        cur = np.repeat(np.repeat(ref, 2, axis=0), 2, axis=1)
        judge = TextJudge()
        with patch.object(judge, '_template', return_value=ref), \
                patch.object(cv2, 'resize', wraps=cv2.resize) as resize:
            self.assertEqual(judge.update(cur)['state'], ST_FOUND)
            self.assertEqual(refcmp.compare(cur, ref)['size'], (960, 540))
            shifted = refcmp.compare(np.roll(cur + 8, 2, axis=1), ref)
            self.assertEqual(shifted['shift'], (2, 0))
            self.assertLess(shifted['diff'], 0.25)
            cur[60:320, 320:660] = (20, 20, 210)
            self.assertEqual(judge.update(cur)['state'], ST_IDLE)
            self.assertGreater(refcmp.compare(cur, ref)['diff'], 0.25)
            self.assertTrue(resize.called)
            for call in resize.call_args_list:
                self.assertIs(call.args[0], ref)
                self.assertEqual(call.args[1], (960, 540))

    def test_large_match_agrees_with_opencv(self):
        rng = np.random.default_rng(42)
        ref = rng.integers(0, 205, (540, 990, 3), dtype=np.uint8)
        noise = rng.integers(0, 205, ref.shape, dtype=np.uint8)
        mixed = cv2.addWeighted(ref, 0.56, noise, 0.44, 0)
        for cur in (ref, ref + 30, np.roll(ref, -2, axis=0), noise, 255 - ref,
                    mixed, np.zeros_like(ref)):
            for tpl in (ref, ref[3:-3, 3:-3]):
                scores = cv2.matchTemplate(cur, tpl, cv2.TM_CCOEFF_NORMED)
                _, expected, _, location = cv2.minMaxLoc(scores)
                score, loc = refcmp.aligned_match(cur, tpl)
                self.assertAlmostEqual(score, expected, delta=1e-5)
                self.assertEqual(loc, location)

    def test_appearance_and_color_preserve_small_target(self):
        roi = np.full((720, 1280, 3), 20, np.uint8)
        roi[260:268, 470:478] = (20, 210, 20)
        with patch.object(cv2, 'resize', side_effect=AssertionError('不应缩小目标')):
            fp = appearance.fingerprint(roi)
            self.assertEqual((fp['w'], fp['h'], fp['has']), (1280, 720, True))
            self.assertEqual(blob.best(roi, blob.GREEN)['area'], 64)


if __name__ == '__main__':
    unittest.main()
