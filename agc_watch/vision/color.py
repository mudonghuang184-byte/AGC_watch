# -*- coding: utf-8 -*-
"""颜色测量：绿色/红色像素占比与主色提取。

单独一个模块，是为了让"状态判据"和"参考图比对"共用同一套测量，
同时避免 vision.state 与 vision.refcmp 互相 import（Python 会在半初始化的
模块上直接抛 ImportError，实测过）。

为什么用通道优势判色而不是"到参考色的欧氏距离"：
    现场是拍屏，自动曝光会让整体亮度漂移，欧氏距离随之整体偏移；
    而"G 明显高于 R 和 B"这类相对关系不受整体亮度影响，抗曝光好得多。
"""

import numpy as np

# 判色阈值（0~255 通道差）
GREEN_MARGIN_R = 25      # G 比 R 高多少算绿
GREEN_MARGIN_B = 10      # G 比 B 高多少算绿
RED_MARGIN_G = 30
RED_MARGIN_B = 20
MIN_LEVEL = 60           # 太暗的像素不参与判色（黑屏/背光）


def color_ratios(roi_bgr):
    """返回 (绿占比, 红占比)。输入必须三通道 BGR。"""
    if roi_bgr is None or roi_bgr.ndim != 3 or roi_bgr.shape[2] < 3:
        return 0.0, 0.0
    b = roi_bgr[:, :, 0].astype(np.int16)
    g = roi_bgr[:, :, 1].astype(np.int16)
    r = roi_bgr[:, :, 2].astype(np.int16)
    greenish = (g > r + GREEN_MARGIN_R) & (g > b + GREEN_MARGIN_B) & (g > MIN_LEVEL)
    reddish = (r > g + RED_MARGIN_G) & (r > b + RED_MARGIN_B) & (r > MIN_LEVEL)
    total = float(roi_bgr.shape[0] * roi_bgr.shape[1]) or 1.0
    return float(greenish.sum()) / total, float(reddish.sum()) / total


def dominant_color(roi_bgr):
    """取 ROI 内主要色块的平均色（RGB），用于"从画面取色"标定与界面展示。"""
    g_ratio, r_ratio = color_ratios(roi_bgr)
    b = roi_bgr[:, :, 0].astype(np.int16)
    g = roi_bgr[:, :, 1].astype(np.int16)
    r = roi_bgr[:, :, 2].astype(np.int16)
    if g_ratio >= r_ratio:
        mask = (g > r + GREEN_MARGIN_R) & (g > b + GREEN_MARGIN_B) & (g > MIN_LEVEL)
    else:
        mask = (r > g + RED_MARGIN_G) & (r > b + RED_MARGIN_B) & (r > MIN_LEVEL)
    if not mask.any():
        return None
    return [int(r[mask].mean()), int(g[mask].mean()), int(b[mask].mean())]
