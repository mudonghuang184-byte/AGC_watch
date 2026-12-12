# -*- coding: utf-8 -*-
"""区域文字快照：把一块区域里"看到的字"抽出来，既给人看，也给卡死判据当佐证。

为什么单独做一层（和 vision/text.py 不是一回事）：
    text 判据问的是"我要的那个词在不在"——它有关键字，命中/未命中就是结论；
    这里问的是"这块区域现在写着什么"——不预设内容，整块图的多行文字全抽出来。
    两个用途：
      1. 可视化：把抽到的文字摆在画面下方，值班人员不用眯着眼看 960×544 的糊图，
         也能知道"现在画面上是 13.09 / 14:52:01"，一眼判断是真卡了还是框错了。
      2. 卡死佐证：大区域里"时间列一分钟只跳一个数字"时，整块像素的变化率可能
         低于 R_move，单靠帧差会误报卡死；而文字从 14:52:01 变成 14:53:01 是
         明确的"画面还活着"。反之文字一直一模一样，则支持"卡死"的结论。

必须防的一件事：OCR 本身会抖。
    "同一帧图两次识别结果不同"是常态（形近字、空格、漏字）。如果把一次
    抖动当成"文字变了"，就会不停地把静默计时清零——真卡死了反而报不出来，
    这比误报严重得多。所以沿用指令时间判据的做法：**连续两次读到同一个新值
    才认账**（samples=2）。认账时把"变化时刻"回溯到第一次读到的时刻，
    因此报警时间仍然是"最后一次变化 + D"，不会因为确认而整体推后。

抽不出字是安全的：不推进静默起点，交给帧差判据决定，界面显示"读不出"。
"""

import re
import time
import unicodedata

from . import ocr as ocr_mod

# 先按空白/标点切 token，再逐个归一化。
# 不能先 normalize 再切：normalize 会把空白全部删掉，相邻两个字段会粘成一个
# 巨长的 token（"09调度计划定值时间"），OCR 少认一个空格就整串对不上，
# 反而把"没变"判成"变了"。切完再归一，空格多一个少一个都不影响。
_RAW_TOKEN = re.compile(r'[0-9a-zA-Z\u4e00-\u9fff]+')

MAX_LINES = 8


def tokens(text):
    """把识别文本切成可比较的 token 序列（NFKC + 小写，保留字段边界）。"""
    if not text:
        return []
    s = unicodedata.normalize('NFKC', str(text))
    return [ocr_mod.normalize(t) for t in _RAW_TOKEN.findall(s) if t.strip()]


def token_diff(a, b):
    """比较两个 token 序列，返回 (是否不同, 不同个数, 相同比例)。

    按位置比而不是集合比：行序、字段顺序在画面里是固定的，
    位置错位就说明"内容确实换了地方/换了值"，这本身就是变化。
    """
    if a == b:
        return False, 0, 1.0
    n = max(len(a), len(b))
    if n == 0:
        return False, 0, 1.0
    same = sum(1 for i in range(min(len(a), len(b))) if a[i] == b[i])
    return True, n - same, same / float(n)


class TextSnapshot(object):
    """一块区域的文字快照器。samples=2 表示"新值要连读两次才认"。"""

    def __init__(self, samples=2, max_lines=MAX_LINES):
        self.samples = max(1, int(samples))
        self.max_lines = int(max_lines)
        self.reset()

    def reset(self):
        self._commit = []          # 已认账的 token
        self._commit_text = ''
        self._same_since = None    # 当前内容从什么时候开始没变
        self._cand = None          # (tokens, text, t)
        self._cand_hits = 0
        self.last = {'text': '', 'lines': [], 'readable': False,
                     'changed': False, 'change_t': None, 'age': 0.0,
                     'note': '尚未采样', 'cost_ms': 0.0}

    # ------------------------------------------------------------------
    def update(self, roi_bgr, now, fast=False):
        """识别一次并更新状态。返回结果 dict（同时缓存在 self.last）。"""
        now = time.time() if now is None else float(now)
        lines = []
        text = ''
        readable = False
        note = ''
        cost = 0.0
        variant = ''

        if roi_bgr is None or getattr(roi_bgr, 'size', 0) == 0:
            note = '区域为空'
        elif not ocr_mod.available():
            note = 'OCR 不可用（%s）' % ocr_mod.status().get('note', '')
        else:
            try:
                rep = ocr_mod.recognize_ex(roi_bgr, fast=fast)
                text = rep.get('text') or ''
                variant = rep.get('variant') or ''
                cost = float(rep.get('cost_ms') or 0.0)
            except Exception as exc:      # OCR 出错不能影响卡死判定
                note = 'OCR 调用失败：%s' % exc
                text = ''
            lines = [ln.strip() for ln in (text or '').splitlines() if ln.strip()]
            if len(lines) > self.max_lines:
                lines = lines[:self.max_lines]
            readable = bool(tokens(text))
            if not readable and not note:
                note = '区域内没认到文字'

        changed = False
        change_t = None
        toks = tokens(text) if readable else []

        if readable:
            if not self._commit:
                # 第一次读到内容：直接当基准，不算"变化"（否则开机就报一次）
                self._commit = toks
                self._commit_text = text
                self._same_since = now
                self._cand = None
                self._cand_hits = 0
            elif toks == self._commit:
                self._cand = None
                self._cand_hits = 0
            else:
                if self._cand is not None and toks == self._cand[0]:
                    self._cand_hits += 1
                else:
                    self._cand = (toks, text, now)
                    self._cand_hits = 1
                if self._cand_hits >= self.samples:
                    # 认账：内容确实换了，把"变化时刻"回溯到第一次读到它的时刻
                    changed = True
                    change_t = self._cand[2]
                    self._commit = list(self._cand[0])
                    self._commit_text = self._cand[1]
                    self._same_since = change_t
                    self._cand = None
                    self._cand_hits = 0

        if self._same_since is None:
            self._same_since = now
        age = max(0.0, now - self._same_since)

        if readable and not note:
            note = ('文字有更新（%s）' % variant) if changed else '文字未变化'
        shown = text if readable else self._commit_text

        self.last = {
            'text': shown,
            'raw': text,
            'lines': lines if readable else
                     [ln for ln in (self._commit_text or '').splitlines() if ln.strip()],
            'readable': readable,
            'changed': changed,
            'change_t': change_t,
            'age': age,
            'note': note,
            'cost_ms': cost,
            'variant': variant,
            'pending': bool(self._cand is not None and self._cand_hits < self.samples),
        }
        return self.last
