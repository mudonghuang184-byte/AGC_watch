# -*- coding: utf-8 -*-
"""色块目标检测：在这块 ROI 里"找压板"，而不是"数绿红像素"。

为什么要在颜色占比之外再加一层
------------------------------
原来的状态判据是**整块 ROI 的绿/红像素占比**（vision/color.py）：绿占多数就判
"投入"、红占多数就判"退出"。这对"一块 ROI 里只有压板本身"是够的，但现场框选
不可能每次都框得那么准——框大一圈就会带进告警条的红字、绿色标题栏、"运行"这类
绿字状态，占比被这些无关像素拉偏，于是压板明明退出了却报"投入"。

这一层做的事很直接：把绿/红像素做连通域，**按"目标"而不是"像素"来比**——

    · 面积太小的是噪点（拍屏摩尔纹、压缩块），丢掉；
    · 填充率太低的是文字笔画/细线（压板灯是实心块/圆），丢掉；
    · 长宽比离谱的是边框/分隔线，丢掉。

剩下的才当成"检出的压板目标"，比的是**目标的大小**。这就是传统 CV 的目标检测，
不需要训练、不需要模型文件，对拍屏的摩尔纹和曝光漂移也稳。

它和 YOLO 的关系
----------------
同样的问题用 YOLO 也能做，而且能识别"这是哪一类压板"。区别在于代价：
YOLO 需要几十~上百张现场标注图 + 一个几十 MB 的模型 + 推理依赖（onnxruntime），
而且 AGC 界面改版后必须重训——模型悄悄失效比判据失效更难发现。
压板是"固定机位、固定位置、两种状态"的问题，本模块这种形状+颜色的判据
已经能覆盖；YOLO 的独有价值在"不用预先框"和"同时认多种目标"，
等现场真的需要那两条时再上（接口就留在这里：``best()`` 返回的就是目标列表）。
"""

import cv2
import numpy as np

# 判色阈值与 vision/color.py 保持同一套，避免"同一个像素在两处颜色不同"
from .color import (GREEN_MARGIN_B, GREEN_MARGIN_R, MIN_LEVEL, RED_MARGIN_B,
                    RED_MARGIN_G)

GREEN = 'green'
RED = 'red'

# 目标的最小绝对像素数：约 6×6。小于这个基本是压缩块与摩尔纹，不是目标。
# 这里**不能用"占 ROI 的百分比"当门槛**：现场把 ROI 框大一圈（想同时带上看标签），
# 压板圆点的占比立刻从 1.7% 掉到 0.3%，好好的目标就被自己的门槛滤掉了。
MIN_AREA_PX = 36
# 占 ROI 这么多以上说明整块都是该颜色，不是"一个目标"
MAX_AREA_RATIO = 0.92
# 填充率 = 目标像素 / 外接矩形面积。文字笔画约 0.2~0.3，实心块/圆 ≥ 0.5
MIN_FILL = 0.35
# 长宽比范围：压板灯、色块都在这个区间内；超出多半是边框或分隔线
MIN_ASPECT, MAX_ASPECT = 0.2, 5.0


def mask_of(roi_bgr, kind):
    """取出某种颜色的二值掩膜，并做一次开运算压掉细碎噪点。"""
    b = roi_bgr[:, :, 0].astype(np.int16)
    g = roi_bgr[:, :, 1].astype(np.int16)
    r = roi_bgr[:, :, 2].astype(np.int16)
    if kind == GREEN:
        m = (g > r + GREEN_MARGIN_R) & (g > b + GREEN_MARGIN_B) & (g > MIN_LEVEL)
    else:
        m = (r > g + RED_MARGIN_G) & (r > b + RED_MARGIN_B) & (r > MIN_LEVEL)
    mask = (m.astype(np.uint8) * 255)
    # 拍屏的摩尔纹会让同一条边碎成点阵；3×3 开运算能把它们并回去，
    # 又不至于吃掉一个真实压板灯（现场压板灯的短边也在 8 像素以上）。
    return cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))


def find(roi_bgr, kind):
    """返回这块 ROI 里所有"像个目标"的该颜色块，按面积从大到小。"""
    if roi_bgr is None or getattr(roi_bgr, 'ndim', 0) != 3 or roi_bgr.shape[2] < 3:
        return []
    h, w = roi_bgr.shape[:2]
    total = float(h * w) or 1.0
    mask = mask_of(roi_bgr, kind)
    n, _labels, stats, cents = cv2.connectedComponentsWithStats(mask, 8,
                                                               cv2.CV_32S)
    out = []
    for i in range(1, n):                       # 0 是背景
        x, y, bw, bh, area = (int(stats[i, cv2.CC_STAT_LEFT]),
                              int(stats[i, cv2.CC_STAT_TOP]),
                              int(stats[i, cv2.CC_STAT_WIDTH]),
                              int(stats[i, cv2.CC_STAT_HEIGHT]),
                              int(stats[i, cv2.CC_STAT_AREA]))
        ratio = area / total
        if area < MIN_AREA_PX or ratio > MAX_AREA_RATIO:
            continue
        if bw <= 0 or bh <= 0:
            continue
        fill = area / float(bw * bh)
        if fill < MIN_FILL:
            continue
        aspect = bw / float(bh)
        if aspect < MIN_ASPECT or aspect > MAX_ASPECT:
            continue
        out.append({'kind': kind, 'area': area, 'ratio': ratio,
                    'bbox': (x, y, bw, bh), 'fill': fill, 'aspect': aspect,
                    'center': (float(cents[i][0]), float(cents[i][1]))})
    out.sort(key=lambda d: d['area'], reverse=True)
    return out


def best(roi_bgr, kind):
    """最大的那个目标（没有则 None）。判"这一块里有没有压板、它是什么颜色"用它。"""
    found = find(roi_bgr, kind)
    return found[0] if found else None


def describe(blob):
    """给界面/日志用的一句话。"""
    if not blob:
        return ''
    x, y, w, h = blob['bbox']
    return '%s目标 %d×%d（%d 像素，填充 %.2f）' % (
        '绿色' if blob['kind'] == GREEN else '红色', w, h,
        blob['area'], blob['fill'])
