# -*- coding: utf-8 -*-
"""状态型判据：软压板 / 硬压板 的"投入 / 退出 / 不确定"三态识别。

为什么不能复用冻结判据：压板退出时 AGC 界面往往还在正常刷新，时钟照跳，
帧差判据完全抓不到这类故障。反过来，冻结判据失效时压板可能仍显示正常。
两类判据覆盖的盲区不同，必须并存（技术方案 5.5）。

三种判定方式

  A. 外观基线（V9 起推荐）
     压板退出**不一定是绿变红**：有的变灰、变黄、变蓝，有的灯直接灭，换主题
     连投入色都变。按颜色枚举必然漏。这里不枚举颜色，改成"学一次正常外观，
     之后只看变没变"（算法见 vision/appearance.py）。
     同时**可以把"状态文字"一起纳入表决**：颜色可能会变、也可能因为屏暗而看不准，
     但状态文字（未闭锁 / 闭锁、投入 / 退出）一定会跟着变。两个通道互相佐证：
         外观变 + 文字变 -> 双证据，直接报（最可信）
         外观变、文字没变/读不出 -> 也报，说明写清"仅外观变化"，提示核对
         外观没变、文字变了 -> 也报（文字是最直接的状态证据）
         两个都没变 -> 正常
     这就是"不能把颜色和状态隔离开判"的落地：它们不再是两条各报各的判据。

     还可以再加**第三个通道：与"正确状态"图片比对**（``use_ref``）。它和 C 用的是
     同一套算法，但在这里不是独立的判定方式，而是和外观、文字一起表决：
     三个通道任何一个说"变了"就报，全都没变才放行。它比外观基线严格得多——
     背景、旁边标题栏、文字位置都要对得上，适合"这块画面本来就该一模一样"的场景。
     代价是机位/窗口/分辨率一变就得重新上图，所以默认关闭、只做可选。

  B. 颜色判别（V4.6 起，保留兼容）
     现场画面里压板状态是"绿色圆点/色块 = 投入，红色 = 退出"，颜色是最稳的特征——
     对拍屏摩尔纹不敏感、单帧即可判定、无需训练。相较之下模板比对怕反光，OCR 怕模糊。
     用通道优势判色（G 明显高于 R、B 判绿；R 明显高于 G、B 判红），比"到参考色的
     欧氏距离"更抗自动曝光和明暗变化。

  C. 参考图比对（用户上传"正确状态"截图）
     算法见 vision/refcmp.py（色度残差 + 绿红占比 + 结构相关，含 ±3px 对齐容差）。
     与 A 的差别：C 比的是整块 ROI 的像素，画面任何角落变了都会拉高差异，
     改分辨率/改窗口要重新上传；A 只盯一个显著目标，对背景与无关文字不敏感。

共同点：三态而非二态。判不准时输出"不确定"/"未配置"，由上层按 fail-safe 推送
提示而不是沉默——监测系统失效比误报更危险。去抖：连续 N 个采样周期一致才认账。
"""

import os

import numpy as np

from . import appearance
from . import refcmp
from . import blob
from .text import ST_FOUND, ST_IDLE, ST_UNAVAILABLE, TextJudge

ST_WARMUP = 'warmup'
ST_IN = '投入'
ST_OUT = '退出'
ST_UNKNOWN = '不确定'

# 参考图比对的三种结论
ST_MATCH = '一致'          # 与上传的正确状态图一致
ST_DIFF = '偏离'           # 与正确状态图明显不同 —— 这就是"状态变了"
ST_ABSENT = '未配置'        # 选了参考图比对，但参考图不存在/读不出来

MODE_COLOR = 'color'
MODE_REF = 'ref'
MODE_APPEAR = 'appear'

# 判色阈值与测量函数都搬到 vision/color.py 了（refcmp 也要用，放在这里会互相 import）。
# 这里保留同名导出，历史调用方（task_dialog 等）无需改动。
from .color import (GREEN_MARGIN_B, GREEN_MARGIN_R, MIN_LEVEL, RED_MARGIN_B,
                    RED_MARGIN_G, color_ratios, dominant_color)  # noqa: E402,F401


class StateJudge(object):
    """单块 ROI 的状态判据（颜色三态 或 参考图比对）。"""

    def __init__(self, name='state', expect='投入', debounce=2,
                 min_ratio=0.02, ratio_gap=1.5, colors=None, warmup_samples=1,
                 mode=MODE_COLOR, ref='', ref_threshold=0.25, alarm_unknown=True,
                 use_blob=True, base=None, appear_threshold=0.35,
                 hint_keyword='', hint_fuzzy=0.82, hint_fn=None,
                 use_ref=False):
        self.name = name
        self.expect = expect if expect in (ST_IN, ST_OUT) else ST_IN
        self.debounce = max(1, int(debounce))
        self.min_ratio = float(min_ratio)
        self.ratio_gap = float(ratio_gap)
        self.colors = colors or {}
        self.warmup_samples = int(warmup_samples)
        # 色块目标检测（vision/blob.py）。默认开：现场框选很难刚好只框住压板，
        # 直接数整块 ROI 的绿红像素会被旁边告警条的红字带偏。
        self.use_blob = bool(use_blob)

        # ---- 外观基线（MODE_APPEAR）----
        # base 是"正常时这块长什么样"的指纹（vision/appearance.py 生成）。
        # 空 = 还没学，按"未配置"走 fail-safe 提示，而不是假装正常。
        self.base = dict(base) if isinstance(base, dict) and base else None
        self.appear_threshold = float(appear_threshold)
        # 状态文字佐证：不是独立判据，而是外观通道之外的第二个证据。
        # 命中 hint_keyword 视为"文字说状态变了"（例如退出/闭锁）。
        self.hint_keyword = (hint_keyword or '').strip()
        self.hint_fuzzy = float(hint_fuzzy)
        self._hint = hint_fn            # 测试用注入点，生产走 TextJudge
        self._hint_judge = None
        self._hint_cache = None         # (text, hit) 供界面显示
        self.hint_hit = None            # True 命中 / False 未命中 / None 未核对
        self.hint_text = ''
        self.appear = None              # 最近一次 diff() 结果
        # 第三通道（仅 MODE_APPEAR 用）：与"正确状态"图片比对。
        # 默认关：它比的是整块 ROI，背景/文字位置稍变就红，只在"画面本该一模一样"
        # 的场景下才划算；开了就必须有图，否则整条状态判据按"未配置"走 fail-safe。
        self.use_ref = bool(use_ref)
        self.ref_diff = 0.0             # 与参考图的差异 0~1
        self.ref_ok = None              # True 在阈值内 / False 超限 / None 没启用

        # 判不出状态时要不要报警（V4.9）。默认要。
        # 现场教训：压板退出伴随位置信号丢失时，画面既没有绿也没有红，判据只能给
        # "不确定"。若把这种情况当静默处理，正好漏掉最需要人来看的那一刻——
        # 监测系统失效比误报危险得多，所以默认 fail-safe 报警。
        self.alarm_unknown = bool(alarm_unknown)

        self.mode = mode if mode in (MODE_COLOR, MODE_REF, MODE_APPEAR) else MODE_COLOR
        self.ref_path = ref or ''
        self.ref_threshold = float(ref_threshold)
        self._ref_img = None
        self._ref_mtime = None

        self.state = ST_WARMUP          # 已确认的稳定态
        self.raw = ST_WARMUP            # 本帧的即时判断
        self.ratio_g = 0.0
        self.ratio_r = 0.0
        self.diff = 0.0                 # 参考图模式：与参考图的差异度
        self.sim = 0.0                  # 参考图模式：相似度 = 1 - diff
        self.shift = (0, 0)             # 参考图模式：检测到的像素位移
        self.note = ''                  # 本帧给界面看的一句说明
        self.hint_hit = None
        self.hint_text = ''
        self.appear = None
        self._n = 0
        self._cand = None
        self._cand_n = 0
        self._alarmed = False

    # ------------------------------------------------------------------
    def _ref(self):
        """按文件修改时间缓存参考图：重新上传后无需重启即可生效。"""
        p = self.ref_path
        if not p or not os.path.exists(p):
            return None
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            return None
        if self._ref_img is None or mtime != self._ref_mtime:
            self._ref_img = refcmp.load_image(p)
            self._ref_mtime = mtime
        return self._ref_img

    def ready(self):
        """配置是否完整（参考图模式必须有可读的参考图；外观模式必须先学基线）。"""
        if self.mode == MODE_REF:
            return self._ref() is not None
        if self.mode == MODE_APPEAR:
            if not self.base:
                return False
            # 勾了"同时比对图片"却没图 = 这一路会静默失效，必须当未配置报出来
            if self.use_ref:
                return self._ref() is not None
            return True
        return True

    def reset(self):
        self.state = ST_WARMUP
        self.raw = ST_WARMUP
        self._n = 0
        self._cand = None
        self._cand_n = 0
        self._alarmed = False

    # ------------------------------------------------------------------
    def _classify(self, roi):
        if self.mode == MODE_REF:
            return self._classify_ref(roi)
        if self.mode == MODE_APPEAR:
            return self._classify_appear(roi)
        return self._classify_color(roi)

    # ------------------------------------------------------------------
    def _hint_of(self, roi):
        """第二通道：状态文字。返回 (True 命中 / False 未命中 / None 未核对, 原文)。

        None 表示"这一路没结果"（没配关键字、OCR 不可用、框里读不出字）。
        未核对**不等于正常**——只有 True 才能单独把结论推向"变了"，
        False 只能作为"外观变了但文字没变"的反向佐证，不能把外观的报警压掉。
        """
        if self._hint is not None:          # 测试注入
            try:
                v = self._hint(roi)
            except Exception:
                return None, ''
            return (None if v is None else bool(v)), ''
        if not self.hint_keyword:
            return None, ''
        if self._hint_judge is None:
            self._hint_judge = TextJudge(name=self.name, mode='ocr',
                                         keyword=self.hint_keyword,
                                         fuzzy=self.hint_fuzzy, state_mode=True)
        try:
            v = self._hint_judge.update(roi)
        except Exception:
            return None, ''
        text = (v.get('text') or '').strip()
        st = v.get('state')
        if st not in (ST_FOUND, ST_IDLE):
            return None, text
        return (st == ST_FOUND), text

    def _classify_appear(self, roi):
        """外观基线 + （可选）正确状态图片 + 状态文字，三通道联合表决。

        单靠颜色会漏（灰/黄/灭灯都判不出来），单靠文字会漏（糊、栽字、换措辞），
        单靠图片会吵（背景动一下就红）。三个一起看才稳：任一路说"变了"就报，
        三路都说"没变"才放行；读不出的通道不参与表决，但也不假装正常。
        """
        if roi is None or roi.size == 0 or roi.ndim != 3 or roi.shape[2] < 3:
            return ST_UNKNOWN
        if not self.base:
            self.note = '还没学"正常外观"：框好区域后点"取当前画面为正常"'
            return ST_ABSENT

        fp = appearance.fingerprint(roi)
        if fp is None:
            self.note = '画面尺寸异常，读不出外观'
            return ST_UNKNOWN
        r = appearance.judge(self.base, fp, self.appear_threshold)
        self.appear = r
        self.ratio_g = self.ratio_r = 0.0

        # 第三通道：与"正确状态"图片比对。它比外观基线严格：整块 ROI 的色度、
        # 绿红占比、结构都要对得上，背景动了、旁边文字挪了都算不一致。
        ref_bad = False
        if self.use_ref:
            ref = self._ref()
            if ref is None:
                self.note = ('已勾选"同时与正确状态图片比对"，但图片不存在或读不出来（%s）'
                             % (self.ref_path or '未上传'))
                return ST_ABSENT
            rr = refcmp.compare(roi, ref)
            if rr is None:
                self.note = '正确状态图片尺寸异常，比对不了：%s' % self.ref_path
                return ST_ABSENT
            self.ref_diff = float(rr['diff'])
            self.ref_ok = bool(self.ref_diff <= self.ref_threshold)
            ref_bad = not self.ref_ok
            self.ratio_g, self.ratio_r = rr['ratio_g'], rr['ratio_r']
        else:
            self.ref_diff, self.ref_ok = 0.0, None

        hit, htext = self._hint_of(roi)
        self.hint_hit, self.hint_text = hit, htext

        # 相似度取各通道里最差的一项：任一路"不像"就不该显示成"很像"
        sim = 1.0 - r['score']
        if self.use_ref:
            sim = min(sim, 1.0 - self.ref_diff)
        self.sim = max(0.0, min(1.0, sim))

        ref_txt = ('图片差异 %.3f（阈值 %.2f，%s）'
                   % (self.ref_diff, self.ref_threshold,
                      '超限' if ref_bad else '在限内')) if self.use_ref else ''

        if r['changed'] or ref_bad:
            head = ('外观%s' % r['note']) if r['changed'] else '外观无明显变化'
            if ref_txt:
                head += '；' + ref_txt
            if hit is True:
                self.note = '%s；状态文字也变了（识别到「%s」）—— 多证据' % (
                    head, htext or self.hint_keyword)
            elif hit is False:
                self.note = ('%s；状态文字没变（识别到「%s」），'
                             '可能是同色异形，请核对画面' % (head, htext or ''))
            else:
                self.note = '%s；状态文字未核对' % head
            return ST_DIFF

        if hit is True:
            self.note = ('外观%s，但状态文字已变（识别到「%s」）—— 以文字为准'
                         % ('与图片都正常' if self.use_ref else '没变',
                            htext or self.hint_keyword))
            return ST_DIFF

        if self.hint_keyword and hit is None:
            self.note = '状态文字未能核对，请检查 OCR 和框选范围'
            return ST_UNAVAILABLE

        tail = ('；' + ref_txt) if ref_txt else ''
        if hit is False:
            self.note = '与正常外观一致；状态文字也正常（「%s」）%s' % (
                htext or '', tail)
        else:
            self.note = '与正常外观一致（%s）%s' % (
                r['note'] or '外观无明显变化', tail)
        return ST_MATCH

    def _classify_color(self, roi):
        if roi is None or roi.size == 0 or roi.ndim != 3 or roi.shape[2] < 3:
            return ST_UNKNOWN
        g_ratio, r_ratio = color_ratios(roi)
        self.ratio_g, self.ratio_r = g_ratio, r_ratio

        # 先按"目标"判（vision/blob.py）：找压板样色块，比目标大小而不是像素占比。
        # 现场框选很难每次都框得刚好——框大一圈就会带进告警条红字、绿色标题栏，
        # 占比被无关像素拉偏，压板退出了却报"投入"。按目标比就没这个问题。
        if self.use_blob:
            gb = blob.best(roi, blob.GREEN)
            rb = blob.best(roi, blob.RED)
            # 门槛：绝对像素下限（压板圆点至少几十像素）与用户 min_ratio 的
            # 四分之一取大。用四分之一而不是全值，是因为 min_ratio 的本意是
            # "整块 ROI 里至少这么多是这颜色"，而块法问的是"有没有一个目标"。
            floor = max(float(blob.MIN_AREA_PX),
                        self.min_ratio * 0.25 * float(roi.shape[0] * roi.shape[1]))
            if gb is not None and gb['area'] < floor:
                gb = None
            if rb is not None and rb['area'] < floor:
                rb = None
            if gb is not None or rb is not None:
                ga = gb['area'] if gb else 0
                ra = rb['area'] if rb else 0
                if ga >= ra * self.ratio_gap:
                    self.note = '检出%s' % blob.describe(gb)
                    return ST_IN
                if ra >= ga * self.ratio_gap:
                    self.note = '检出%s' % blob.describe(rb)
                    return ST_OUT
                self.note = ('绿/红目标大小接近（%d / %d 像素），按不确定处理'
                             % (ga, ra))
                return ST_UNKNOWN

        # 回落到整块占比法：ROI 里没有成形的色块（纯色块、渐变、极暗）时，
        # 目标检测无能为力，占比仍然是能给出结论的那一层。
        if g_ratio < self.min_ratio and r_ratio < self.min_ratio:
            return ST_UNKNOWN
        if g_ratio >= r_ratio * self.ratio_gap:
            return ST_IN
        if r_ratio >= g_ratio * self.ratio_gap:
            return ST_OUT
        return ST_UNKNOWN

    def _classify_ref(self, roi):
        if roi is None or roi.size == 0 or roi.ndim != 3 or roi.shape[2] < 3:
            return ST_UNKNOWN
        ref = self._ref()
        if ref is None:
            self.note = '参考图未配置或读不出来'
            return ST_ABSENT
        r = refcmp.compare(roi, ref)
        if r is None:
            self.note = '参考图尺寸异常（%s）' % self.ref_path
            return ST_ABSENT
        self.diff = r['diff']
        self.sim = 1.0 - r['diff']
        self.shift = r['shift']
        # ratio 字段给界面画曲线用：这里填相似度，越高越正常
        self.ratio_g, self.ratio_r = r['ratio_g'], r['ratio_r']
        ok = r['diff'] <= self.ref_threshold
        self.note = '与参考图%s：差异 %.3f（阈值 %.2f）' % (
            '一致' if ok else '不一致', r['diff'], self.ref_threshold)
        if r['shift'] != (0, 0):
            self.note += '　画面偏移 %+d,%+d 像素（已在容差内校正）' % r['shift']
        return ST_MATCH if ok else ST_DIFF

    def update(self, roi_bgr, now=None):
        now = 0.0 if now is None else float(now)
        self._n += 1
        self.note = ''                      # 说明按帧重算，别把上一帧的话带出来
        self.raw = self._classify(roi_bgr)

        # 未配置：不进入状态机，也不去抖，直接如实上报，免得"沉默"
        if self.raw == ST_ABSENT:
            self.state = ST_ABSENT
            return self._verdict(now, ST_ABSENT, alarm=False)

        # 缺证据会中断连续计数，但不能改写上次可信状态。
        if self.raw == ST_UNAVAILABLE:
            self._cand_n = 0
            return self._verdict(now, ST_UNAVAILABLE, alarm=False)

        if self._n <= self.warmup_samples:
            self.state = ST_WARMUP
            return self._verdict(now, ST_WARMUP, alarm=False)

        # 去抖：连续 debounce 次一致才认账；不确定态同一处理
        if self.raw == self._cand:
            self._cand_n += 1
        else:
            self._cand = self.raw
            self._cand_n = 1
        if self._cand_n >= self.debounce:
            self.state = self.raw

        # 期望状态之外（不含未知）才算异常；不确定单独按警告上报，见 runner
        if self.mode in (MODE_REF, MODE_APPEAR):
            bad = self.state == ST_DIFF
        else:
            bad = self.state in (ST_IN, ST_OUT) and self.state != self.expect
        alarm = bad and not self._alarmed
        if bad:
            self._alarmed = True
        else:
            self._alarmed = False
        return self._verdict(now, self.state, alarm)

    # ------------------------------------------------------------------
    def _verdict(self, now, state, alarm):
        if self.mode == MODE_REF:
            if state == ST_UNKNOWN:
                text = '状态无法确认'
            elif state == ST_ABSENT:
                text = '未上传正确状态图片'
            elif state == ST_WARMUP:
                text = '初始化'
            elif state == ST_MATCH:
                text = '与正确状态一致'
            else:
                text = '与正确状态不一致'
            detail = self.note or text
            ratio = self.sim
        elif self.mode == MODE_APPEAR:
            if state == ST_UNKNOWN:
                text = '状态无法确认'
            elif state == ST_ABSENT:
                text = ('还没学正常外观' if not self.base
                        else '图片比对已开启但缺图')
            elif state == ST_WARMUP:
                text = '初始化'
            elif state == ST_MATCH:
                text = '与正常外观一致'
            else:
                text = '外观或状态文字已变'
            detail = self.note or text
            ratio = self.sim
        else:
            if state == ST_UNKNOWN:
                text = '状态无法确认'
            elif state == ST_WARMUP:
                text = '初始化'
            elif state == self.expect:
                text = '状态正常（%s）' % state
            else:
                text = '状态异常：当前%s，期望%s' % (state, self.expect)
            detail = self.note or ('绿 %.1f%%　红 %.1f%%　%s'
                                   % (self.ratio_g * 100, self.ratio_r * 100, text))
            ratio = max(self.ratio_g, self.ratio_r)
        return {
            'name': self.name,
            't': now,
            'state': state,
            'raw': self.raw,
            'mode': self.mode,
            'alarm': alarm,
            'ratio': ratio,
            'diff': self.diff,
            'sim': self.sim,
            'ratio_g': self.ratio_g,
            'ratio_r': self.ratio_r,
            # 外观模式的证据（界面/日志用）：哪一项变了、文字通道与图片通道的结果
            'appear': self.appear,
            'hint_hit': self.hint_hit,
            'hint_text': self.hint_text,
            'use_ref': self.use_ref,
            'ref_diff': self.ref_diff,
            'ref_ok': self.ref_ok,
            'silence': 0.0,
            'countdown': 0.0,
            'detail': detail,
        }
