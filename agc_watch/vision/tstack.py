# -*- coding: utf-8 -*-
"""时域叠加：把最近若干帧按"同一块 ROI"取中位数，压掉压缩噪点。

为什么需要它
------------
AGC 画面基本静止，只有时间戳在走。来源若是 h264 编码的网络/录屏视频，
每帧都带着 8×8 块的量化噪声，深色底上的小红字（现场实测字高只有 14 像素）
边缘会被块噪声啃掉一圈，OCR 就把"总"读成"艮"、把"0"读成"ø"。
逐像素取多帧中位数：静止像素的值不变，随机噪声互相抵消，
文字边缘更干净——这是**提高采样质量**，不是提高分辨率。

为什么用中位数而不是均值
------------------------
均值在"跨秒边界"会把两帧不同时刻的文字糊成一个鬼影
（14:52:59 与 14:53:00 混合，读出来是四不像）。
中位数选多数帧的那个值，跨秒时整体倒向帧数更多的那一侧，不会出鬼影。
但 2 帧跨秒是 1:1，中位数就是平均值，照样糊——所以门槛定在 3 帧。

为什么按"秒"限制跨度，而不是按"帧数"
-----------------------------------
这是踩过的坑：一开始只按帧数攒，结果在"每个采样周期才喂一帧"的源上
（每 T_s=10 秒一帧），5 帧就横跨 25 秒，画面内容变了也要等 5 个采样周期
才反映出来，自测里状态/文字告警整体晚了 10 秒。
现在每帧带时间戳，只叠"最近 span 秒内"的帧：
高帧率源（25~30fps）能拿到 5 帧，跨度约 0.2 秒；
低帧率源（5fps）能拿到 3 帧，跨度 0.6 秒；
再低（每个采样才一帧）就自动退回单帧，效果与改造前完全一致。

为什么在 ROI 上算而不是整帧
--------------------------
整帧 5 帧中位数要处理上百万像素，几十毫秒；ROI 往往只有几百×几十像素，
算下来几乎免费。况且卡死判据本来就不该吃叠加（它要的就是相邻帧的真实差分），
只在裁 ROI 的地方做，天然互不干扰。

坐标仍走归一化 rect，对分辨率变化免疫（见 roi.py）。
"""

import numpy as np

from . import roi as roi_mod

# 叠加只取最近这么多秒内的帧。必须明显小于 1 秒：
# 跨度一旦跨过"秒"，时间戳那一格就可能一半新一半旧。
SPAN = 0.6

# 少于这个帧数就不叠（2 帧跨秒时中位数等于平均值，出鬼影）。
MIN_FRAMES = 3


def _median3(a, b, c):
    """三数逐像素取中位：max(min(a,b), min(max(a,b), c))。"""
    return np.maximum(np.minimum(a, b), np.minimum(np.maximum(a, b), c))


def _median5(a, b, c, d, e):
    """五数逐像素取中位（比较网络，6 次 min/max，无排序无拷贝）。

    np.median 对 (5,H,W,3) 是沿第 0 轴做 partition：numpy 得先把跨步内存
    整理成连续块，实测 8.9 ms；这个网络只要 0.32 ms，快 27 倍，结果逐像素一致。
    判据每一拍都要算一次 ROI，这一项直接决定了回放能不能跟得上帧率。
    """
    lo1 = np.minimum(a, b)
    hi1 = np.maximum(a, b)
    lo2 = np.minimum(c, d)
    hi2 = np.maximum(c, d)
    x = np.maximum(lo1, lo2)           # 第 2 小
    y = np.minimum(hi1, hi2)           # 第 2 大
    return np.minimum(np.maximum(x, np.minimum(e, y)), np.maximum(e, y))


def _median_any(rois):
    """任意帧数的逐像素中位数（帧数为 3 或 5 时走比较网络）。

    偶数帧取"偏晚的那一个"（第 n/2 小），**不取中间两个的平均**：
    平均会把 14:52:59 和 14:53:00 混成一个既非前者也非后者的中间值，
    正是这里要避免的鬼影。取具体值保证每个像素都来自某一张真实帧。
    """
    n = len(rois)
    if n == 3:
        return _median3(rois[0], rois[1], rois[2])
    if n == 5:
        return _median5(*rois)
    # 其它帧数：换到最后一轴再 partition，连续内存比沿第 0 轴快 1.5 倍
    arr = np.stack(rois, axis=0)
    at = np.ascontiguousarray(arr.transpose(1, 2, 3, 0) if arr.ndim == 4 else arr.T)
    k = n // 2
    return np.partition(at, k, axis=-1)[..., k]


class FrameStack(object):
    """按时间窗保存最近若干帧的引用，供按 ROI 取中位数。

    size <= 1 视为关闭叠加（等价于直接用当前帧），便于用配置一键退回原行为。
    """

    def __init__(self, size=5, span=SPAN):
        self.size = max(0, int(size or 0))
        self.span = float(span)
        self._buf = []            # [(ts, frame)]，ts 由调用方给，单调递增
        self._disabled = self.size <= 1

    # ------------------------------------------------------------------
    @property
    def enabled(self):
        return not self._disabled

    def clear(self):
        """清空缓冲。跳转播放位置后必须调用，否则新位置的头几帧会和
        跳转前的旧帧叠在一起，出现"上一段和这一段混在一张图上"的鬼影。

        实际上界面每次 seek 都重建 Monitor，缓冲自然为空；这个方法是给
        "复用同一个 Monitor 但换了画面"的场景留的口子。
        """
        self._buf = []

    def push(self, frame, ts=0.0):
        """存入一帧（只存引用，不拷贝）。ts 用判据的时钟，单位秒。"""
        if self._disabled or frame is None:
            return
        # 换源/改分辨率/重连后帧尺寸会变，混着叠会炸，直接重开缓冲。
        if self._buf and self._buf[-1][1].shape != frame.shape:
            self._buf = []
        self._buf.append((float(ts), frame))
        # 时间窗与帧数双限制：高帧率源靠 size 截断，低帧率源靠 span 截断。
        # 比较时带 1e-9 容差：0.2×5 这种浮点累加会算出 0.6000000000000001，
        # 不加容差的话"正好在窗口边上"的那一帧会被误删，帧数少一帧且不可预期。
        newest = float(ts)
        while self._buf and newest - self._buf[0][0] > self.span + 1e-9:
            del self._buf[0]
        while len(self._buf) > self.size:
            del self._buf[0]

    def ready(self):
        """攒够可叠的帧才算真正在叠加。不足时 crop 会退回最新一帧。"""
        return not self._disabled and len(self._buf) >= min(MIN_FRAMES, self.size)

    # ------------------------------------------------------------------
    def median_crop(self, rect):
        """按归一化 rect 裁时间窗内的帧并逐像素取中位数。

        帧数不够、尺寸不一致、或叠加被关闭时，返回最新一帧的裁剪结果
        ——效果等同改造之前，保证"叠加"只会更好、不会让判据失效。
        """
        if not self._buf:
            return None
        rois = []
        for _, f in self._buf:
            r = roi_mod.crop(f, rect)
            if r.size == 0:
                continue
            rois.append(r)
        if not rois:
            return None
        if len(rois) < min(MIN_FRAMES, self.size):
            return rois[-1]
        shape = rois[-1].shape
        for r in rois:
            if r.shape != shape:       # 尺寸不一致（不该发生），退回最新帧
                return rois[-1]
        # min/max 与 partition 都保持输入 dtype（uint8），这里只是为了对齐
        out = _median_any(rois)
        if out.dtype != rois[-1].dtype:
            out = out.astype(rois[-1].dtype)
        return out
