# -*- coding: utf-8 -*-
"""帧差状态机（核心判据）。

设计要点（对应技术方案 5.2 / 5.3 / 5.8）：
1. 判据输出的是连续量 ratio（变化像素占比），不是布尔事件，便于调参与抗干扰；
2. 差分前先减去 ROI 自身均值，抵消家用摄像头自动曝光的缓慢漂移；
3. 采样周期 T_s 与判定时长 D 完全解耦：T_s 决定"多久看一次"，D 决定"多久没变算卡死"；
4. 采样混叠防护：T_s 接近信号周期（如秒位 60 秒）时会周期性误报，这里给出统一校验函数。
"""

import time

import cv2
import numpy as np

# 状态常量
ST_WARMUP = 'warmup'      # 刚启动，参考帧尚未建立
ST_MOVING = 'moving'      # 正常，ROI 在变化
ST_FROZEN = 'frozen'      # 判定为卡死
ST_BLOCKED = 'blocked'    # 遮挡 / 息屏 / 全黑，不判卡死
ST_LUMA = 'luma_suspend'  # 亮度突变（灯光、反光），临时挂起


def check_sample_period(T_s, duty_cycle=60.0, tol=0.5):
    """采样混叠校验（只回答问题，不要求用户改参数）。

    秒位显示以 60 秒为周期循环。若采样周期恰为 60 的整数倍，相邻两次采样会落在
    同一个秒数值上，帧差恒为 0，正常画面也会被误报冻结。
    返回 (是否安全, 说明)。真正的安全化由 safe_sample_period 在参数入口自动完成，
    这个函数只留给自检和文档做验证用。
    """
    if T_s <= 0:
        return False, '采样周期必须为正数'
    k = round(T_s / duty_cycle)
    if k >= 1 and abs(T_s - k * duty_cycle) <= tol:
        return False, ('T_s=%.1fs 是 %.0fs 的整数倍，会与秒位周期混叠'
                       % (T_s, duty_cycle))
    return True, 'OK'


def safe_sample_period(T_s, duty_cycle=60.0, tol=0.5):
    """在参数入口就把混叠点避开，返回可直接使用的采样周期。

    设计原则：混叠是实现的责任，不该让用户去记"别填 60 的整数倍"。
    60→59、120→119，偏差不到 2%，对报警延迟的影响远小于混叠带来的周期性误报。
    """
    try:
        ts = float(T_s)
    except (TypeError, ValueError):
        return 5.0
    if ts <= 0:
        return 5.0
    ok, _ = check_sample_period(ts, duty_cycle, tol)
    if ok:
        return ts
    # 优先往前挪 1 秒；若会挪到 0 或负数则往后挪
    cand = ts - 1.0 if ts - 1.0 > 0 else ts + 1.0
    if not check_sample_period(cand, duty_cycle, tol)[0]:
        cand = ts + 1.0
    return cand


class FreezeJudge(object):
    """单块 ROI 的冻结判据。多块 ROI 各持一个实例，互不影响。"""

    def __init__(self, name='roi', T_s=5.0, D=120.0, T_pix=12.0, R_move=0.015,
                 T_luma=18.0, T_std=3.0, ref_update_samples=6, warmup_samples=2,
                 size=(320, 180), force=False):
        # 混叠在参数入口自动规避：不再因为用户填了 60 的整数倍就抛异常，
        # 也不会让"人记得别填 60"成为使用前提。
        self.name = name
        self.T_s = float(T_s) if force else safe_sample_period(T_s)
        self.D = float(D)
        self.T_pix = float(T_pix)
        self.R_move = float(R_move)
        self.T_luma = float(T_luma)
        self.T_std = float(T_std)
        self.ref_update_samples = int(ref_update_samples)
        self.warmup_samples = int(warmup_samples)
        # size 仅限定一块临时差分数组的像素数，不再缩放采样图。
        self._block_pixels = size[0] * size[1]

        self._prev = None
        self._last_change = None
        self._last_mean = None
        self._base_std = None      # 首帧的方差基线，用来区分"天生纯色"和"突然被遮挡"
        self._n = 0
        self._alarmed = False

        self.state = ST_WARMUP
        self.ratio = 0.0
        self.silence = 0.0

    # ------------------------------------------------------------------
    def reset(self, now=None):
        self._prev = None
        self._last_change = now
        self._last_mean = None
        self._base_std = None
        self._n = 0
        self._alarmed = False
        self.state = ST_WARMUP
        self.ratio = 0.0
        self.silence = 0.0

    # ------------------------------------------------------------------
    def update(self, roi_gray, now=None):
        """喂入一块 ROI 灰度图，返回本次判定结果 dict。

        roi_gray: numpy 数组，单通道或三通道均可（三通道会先转灰度）
        now:      采样时刻（秒）。为 None 时取 time.time()；离线回放可传虚拟时间
        """
        now = time.time() if now is None else float(now)
        if self._last_change is None:
            self._last_change = now

        g = roi_gray
        if g.ndim == 3:
            g = cv2.cvtColor(g, cv2.COLOR_BGR2GRAY)
        if g.size == 0:
            return self._verdict(now, 0.0, 0.0, 0.0, ST_BLOCKED)

        if self._prev is not None and self._prev.shape != g.shape:
            self.reset(now)     # 分辨率变了，上次基准不再是同一批像素
        mean, std = cv2.meanStdDev(g)
        mean_b, std_b = float(mean[0, 0]), float(std[0, 0])
        if self._prev is None:
            self._base_std = std_b
            self._prev = g.copy()
            self._last_mean = mean_b
            self._n = 1
            return self._verdict(now, 0.0, mean_b, std_b, ST_WARMUP)

        # 与"上一次采样帧"比对（相邻帧差分）。不用长期参考帧：定期换参考帧会让
        # 冻结起判时间推迟整整一个刷新周期，实测可多滞后 25~30 秒。
        # 两帧各减全图均值等价于帧差减均值差。分行计算，不能逐块减均值。
        rows = max(1, self._block_pixels // g.shape[1])
        changed = 0
        for y in range(0, g.shape[0], rows):
            d = np.subtract(g[y:y + rows], self._prev[y:y + rows], dtype=np.float64)
            d -= mean_b - self._last_mean
            np.abs(d, out=d)
            changed += np.count_nonzero(d > self.T_pix)
        ratio = float(changed) / g.size
        # "遮挡"必须是从有内容变成没内容：如果这块区域一开始就接近纯色（用户
        # 故意设的不变画面、纯仪表盘底色、锁屏），低方差本来就是它的常态，
        # 再当遮挡就会把静默计时一直清零，静态画面永远报不出卡死。
        # 只有基线方差明显高于阈值、当前方差骤降，才是真遮挡/息屏。
        was_detailed = self._base_std >= max(self.T_std * 2.0, 8.0)
        blocked = std_b < self.T_std and was_detailed
        luma_jump = abs(mean_b - self._last_mean) > self.T_luma

        if blocked:
            # 遮挡 / 息屏：不累计冻结时长，单独报设备异常
            self._last_change = now
            self._alarmed = False
            st = ST_BLOCKED
        elif luma_jump:
            # 灯光/反光突变：挂起，重新计时
            self._last_change = now
            self._alarmed = False
            st = ST_LUMA
        elif ratio > self.R_move:
            self._last_change = now
            self._alarmed = False
            st = ST_MOVING
        else:
            st = ST_MOVING   # 本帧无变化，但未超时；下面的超时判断会覆盖成 FROZEN

        self._n += 1
        self._prev[:] = g           # 只留一张原尺度灰度基准，不引用整张源帧
        self._last_mean = mean_b
        self.ratio = ratio
        self.silence = max(0.0, now - self._last_change)

        if st == ST_MOVING and self._n > self.warmup_samples and self.silence > self.D:
            st = ST_FROZEN

        return self._verdict(now, ratio, mean_b, std_b, st)

    # ------------------------------------------------------------------
    def note_change(self, when, now=None):
        """外部证据（区域文字变了）证明画面还活着：把静默起点推到该时刻。

        为什么需要这个口子：大区域里"时间列一分钟只跳一个数字"时，整块像素的
        变化占比常常低于 R_move，单靠帧差会误报卡死；而文字从 14:52:01 变成
        14:53:01 是明确的"画面在动"。反过来，文字一直一模一样，也是卡死的佐证。

        只接受"已确认"的变化（调用方保证连读两次读到同一个新值）：OCR 本身会抖，
        把一次抖动当成变化会把静默计时无休止清零，真卡死反而永远报不出来——
        这比误报严重得多。变化时刻按第一次读到的时刻回溯，报警时间仍是
        "最后一次变化 + D"，不会因为多确认一次而整体推后。
        """
        now = time.time() if now is None else float(now)
        try:
            when = float(when)
        except (TypeError, ValueError):
            return self._verdict(now, self.ratio, self._last_mean or 0.0,
                                 self._base_std or 0.0, self.state)
        if when > now:                 # 时钟回拨/虚拟时间跳变，别把起点推到未来
            when = now
        if self._last_change is None or when > self._last_change:
            self._last_change = when
        self._alarmed = False
        self.state = ST_MOVING
        self.silence = max(0.0, now - self._last_change)
        return self._verdict(now, self.ratio, self._last_mean or 0.0,
                             self._base_std or 0.0, ST_MOVING)

    # ------------------------------------------------------------------
    def _verdict(self, now, ratio, mean_b, std_b, st):
        self.state = st
        alarm = False
        if st == ST_FROZEN and not self._alarmed:
            alarm = True
            self._alarmed = True
        elif st != ST_FROZEN:
            self._alarmed = False
        # 注意：不能用 `if self._last_change` 判断，虚拟时间从 0.0 开始时会被当成假值，
        # 静默时长会永远显示 0（离线回放必踩）。
        self.silence = (max(0.0, now - self._last_change)
                        if self._last_change is not None else 0.0)
        # 报警时刻回溯到"静止开始 + D"：采样只决定多久发现一次，不应把 D
        # 之外再多算一个采样周期。日志首报时间因此是精确的 D 秒，不是 D+T_s。
        trigger_t = (self._last_change + self.D
                     if st == ST_FROZEN and self._last_change is not None else now)
        return {
            'name': self.name,
            't': now,
            'trigger_t': trigger_t,
            'state': st,
            'alarm': alarm,
            'ratio': ratio,
            'mean': mean_b,
            'std': std_b,
            'silence': self.silence,
            'countdown': max(0.0, self.D - self.silence),
        }


class AggregateJudge(object):
    """多 ROI 加权聚合。

    权重之和 >= 1.0 才会报冻结：主区（1.0）单独可报，辅区（0.5）单独静默不报，
    避免"辅助区域恰被遮挡"造成误报。主辅同时静默时得分 >= 1.5，判定时长按 D 的
    60% 计算，即提前报出（D=120 秒时约 72 秒）。
    """

    EARLY_FACTOR = 0.6
    EARLY_SCORE = 1.5

    def __init__(self, judges):
        self.judges = list(judges)
        self.weights = [float(getattr(j, 'weight', 1.0)) for j in self.judges]
        self._fired = False

    def update(self, roi_map, now):
        """roi_map: {judge_name: roi_gray}"""
        results = {}
        score = 0.0
        max_silence = 0.0
        base_D = 0.0
        for j, w in zip(self.judges, self.weights):
            roi = roi_map.get(j.name)
            if roi is None:
                continue
            r = j.update(roi, now)
            results[j.name] = r
            # "静默"包括两种情况：本帧无变化但未超时（moving），以及已超时（frozen）。
            # 早期版本只统计 moving，导致判据一旦进入 frozen 反而得分为 0、永不聚合上报。
            quiet = (r['state'] in (ST_MOVING, ST_FROZEN)) and r['ratio'] <= j.R_move
            if quiet:
                score += w
                if r['silence'] > max_silence:
                    max_silence = r['silence']
                    base_D = j.D
        if base_D <= 0:
            base_D = max(j.D for j in self.judges)

        factor = self.EARLY_FACTOR if score >= self.EARLY_SCORE else 1.0
        triggered = score >= 1.0 and max_silence > base_D * factor
        alarm = triggered and not self._fired
        self._fired = triggered
        return {'score': score, 'triggered': triggered, 'alarm': alarm, 'rois': results}
