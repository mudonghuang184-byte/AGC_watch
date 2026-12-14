# -*- coding: utf-8 -*-
"""文字型判据：判断监控区域内是否出现"特定文字"。

两条路径，按现场条件自动降级，接口一致：

1. template（默认，无需任何额外依赖）
   把要监测的那块画面（比如告警条出现"事故总"时的样子）存成模板，
   运行时用 cv2.matchTemplate 相关系数比对。同一块屏、同一套字体渲染，
   模板比对照样位置非常稳，这也是商业软件"找图"功能的做法。
   换分辨率时把模板对齐到 ROI 的原始尺寸，保留当前画面的小字细节。

2. ocr（系统自带 OCR，开箱即用）
   ROI 送 vision/ocr.py，再判断关键字是否出现在识别结果里。好处是能留下
   "识别到：事故总动作"这样的文字证据，且换字体/换排版都不怕；关键字用
   模糊匹配，OCR 认错一两个字也能命中。后端细节见 vision/ocr.py。

两条路都只在"未出现 -> 已出现"的上升沿报警，持续出现不会刷屏。
"""

import os

import cv2
import numpy as np

from . import ocr as ocr_mod
from .refcmp import aligned_match

ST_WARMUP = 'warmup'
ST_IDLE = '未出现'
ST_FOUND = '已出现'
ST_ABSENT = '未配置'
ST_UNAVAILABLE = '未读到'


def ocr_available():
    return ocr_mod.available()


def ocr_status():
    return ocr_mod.status()


class TextJudge(object):
    """单块 ROI 的文字出现判据（模板比对 或 OCR 关键字）。"""

    def __init__(self, name='text', mode='template', template='', keyword='',
                 threshold=0.80, fuzzy=0.82, cooldown_samples=6, ocr=None, state_mode=False):
        self.name = name
        self.mode = mode if mode in ('template', 'ocr') else 'template'
        self.template_path = template or ''
        self.keyword = (keyword or '').strip()
        self.threshold = float(threshold)
        self.fuzzy = float(fuzzy)
        self.cooldown_samples = int(cooldown_samples)
        self._ocr = ocr
        self.state_mode = state_mode
        self._tpl = None
        self._tpl_mtime = None
        self._last_found = False
        self._hold = 0
        self._note = ''
        self.score = 0.0
        self.text = ''
        self.variant = ''          # 这次 OCR 采用了哪一路增强（自检用）
        self._last_report = {}      # recognize_ex 的完整报告

    # ------------------------------------------------------------------
    def _template(self):
        """按文件修改时间缓存模板，替换模板后无需重启。"""
        p = self.template_path
        if not p or not os.path.exists(p):
            return None
        mtime = os.path.getmtime(p)
        if self._tpl is None or mtime != self._tpl_mtime:
            img = cv2.imdecode(np.fromfile(p, dtype=np.uint8), cv2.IMREAD_COLOR)
            self._tpl = img
            self._tpl_mtime = mtime
        return self._tpl

    def ready(self):
        if self.mode == 'ocr':
            return bool(self.keyword) and (self._ocr is not None or ocr_mod.available())
        return self._template() is not None

    def reset(self):
        self._last_found = False
        self._hold = 0

    # ------------------------------------------------------------------
    def update(self, roi_bgr, now=None):
        now = 0.0 if now is None else float(now)
        if roi_bgr is None or roi_bgr.size == 0:
            self._note = '文字区域为空，请检查框选范围'
            return self._verdict(now, ST_UNAVAILABLE, False)

        if self.mode == 'ocr':
            return self._update_ocr(roi_bgr, now)
        return self._update_template(roi_bgr, now)

    def _update_template(self, roi, now):
        tpl = self._template()
        if tpl is None:
            self._note = '未设置模板'
            return self._verdict(now, ST_ABSENT, False)

        th, tw = tpl.shape[:2]
        if tw < 4 or th < 4:
            self._note = '模板过小'
            return self._verdict(now, ST_ABSENT, False)
        h, w = roi.shape[:2]
        if min(h, w) < 4:
            self._note = '文字区域过小，请重新框选'
            return self._verdict(now, ST_UNAVAILABLE, False)
        if (th, tw) != (h, w):
            tpl = cv2.resize(tpl, (w, h), interpolation=cv2.INTER_AREA)
        self.score, _ = aligned_match(roi, tpl)
        found = self.score >= self.threshold
        self._note = '模板相似度 %.3f（阈值 %.2f）' % (self.score, self.threshold)
        return self._verdict(now, ST_FOUND if found else ST_IDLE, found)

    def _update_ocr(self, roi, now):
        if not self.keyword:
            self._note = '未设置关键字'
            return self._verdict(now, ST_ABSENT, False)
        error = ''
        try:
            if self._ocr is not None:
                self.text = self._ocr(roi) or ''
            elif not ocr_mod.available():
                self._note = 'OCR 不可用，请检查本机识别组件（%s）' % ocr_mod.status().get('note', '')
                return self._verdict(now, ST_UNAVAILABLE, False)
            else:
                # 由 OCR 按关键字匹配度择优，单路失败不否定其它路。
                rep = ocr_mod.recognize_ex(roi, keyword=self.keyword, fuzzy=self.fuzzy,
                                           state_mode=self.state_mode)
                self.text = rep.get('text') or ''
                self.variant = rep.get('variant') or ''
                self._last_report = rep
                if not rep.get('valid_routes'):
                    error = rep.get('error')
        except Exception as exc:
            self._note = 'OCR 调用失败，请检查本机识别组件：%s' % (str(exc) or type(exc).__name__)
            return self._verdict(now, ST_UNAVAILABLE, False)

        found, score, snippet = ocr_mod.match(self.text, self.keyword, self.fuzzy,
                                              state_mode=self.state_mode)
        self.score = float(score)
        tag = ('（%s）' % self.variant) if self.variant else ''
        if found:
            self._note = '识别到：%s%s' % (snippet or '', tag)
        elif error:
            self._note = 'OCR 识别失败，请检查框选范围和识别组件：%s' % error
            return self._verdict(now, ST_UNAVAILABLE, False)
        elif self.text.strip():
            self._note = '未匹配（最像「%s」相似度 %.2f，阈值 %.2f%s）' % (
                snippet or '', score, self.fuzzy, tag)
        else:
            self._note = '区域内未识别到文字（已试多路增强）'
        return self._verdict(now, ST_FOUND if found else ST_IDLE, found)

    # ------------------------------------------------------------------
    def _verdict(self, now, state, found):
        # 只在"未出现 -> 已出现"的边沿上报，持续出现不重复刷屏
        alarm = found and not self._last_found
        if state in (ST_FOUND, ST_IDLE):
            self._last_found = found
        else:
            self.score = 0.0
            self.text = self.variant = ''
        return {
            'name': self.name,
            't': now,
            'state': state,
            'alarm': alarm,
            'ratio': self.score,
            'score': self.score,
            'text': self.text,
            'silence': 0.0,
            'countdown': 0.0,
            'detail': self._note,
        }
