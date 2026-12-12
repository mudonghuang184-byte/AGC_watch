# -*- coding: utf-8 -*-
"""报警截图的两件事：只截框选区域、卡死时给"两次采样对比图"。

为什么要单独一个模块（V8，2026-12-12）
--------------------------------------
现场反馈两条：
  1. 报警截图存的是**整屏 1920×1080**，想核对自己框的那块还得放大去找，
     而且旁边别的东西也一起入了档（有台账性质，不该带上无关画面）；
  2. 卡死报警时只给一张静止画面，值班看不出"它到底动没动过"——
     对比图能一眼看出这两次采样之间有没有变化。

对比图不是"前后两帧差多少"的算法输出，而是把**上一次采样**和**本次采样**
按同一块区域并排摆在用户眼前，角标写清各自时刻与差异比例。判据变没变、
值停在哪一位，肉眼直接对。
"""

import os

import cv2
import numpy as np

BG = (26, 22, 20)            # BGR，和界面里的截图底色一致
FG = (238, 241, 245)
BAR_H = 26
GAP = 8
BORDER = (90, 90, 96)

_FONT_CANDIDATES = (
    'C:/Windows/Fonts/msyh.ttc',
    'C:/Windows/Fonts/msyhbd.ttc',
    'C:/Windows/Fonts/simhei.ttf',
    'C:/Windows/Fonts/simsun.ttc',
)


def _font(size):
    """拿一个能画中文的字体；拿不到就返回 None（退化成 cv2 的英文标注）。"""
    try:
        from PIL import ImageFont
    except Exception:
        return None
    for p in _FONT_CANDIDATES:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                continue
    return None


def _draw_labels(img_bgr, labels, font_px=15):
    """在图上画一排左对齐的文字（labels: [(x, y, text)]）。

    Why PIL：cv2.putText 只支持 ASCII（Hershey 字体没有中文），
    而这里的角标必须是"上次采样 21:25:57"这种中文，值班才看得懂。
    Pillow 是 rapidocr 的依赖，现场机器上一定在；万一不在就退回 ASCII。
    """
    font = _font(font_px)
    if font is not None:
        try:
            from PIL import Image, ImageDraw
            rgb = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB)
            pil = Image.fromarray(rgb)
            dr = ImageDraw.Draw(pil)
            for x, y, text in labels:
                dr.text((x, y), text, font=font, fill=(FG[2], FG[1], FG[0]))
            out = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
            return out
        except Exception:
            pass
    for x, y, text in labels:
        cv2.putText(img_bgr, text, (x, y + font_px),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, FG, 1, cv2.LINE_AA)
    return img_bgr


def _fit(prev, cur):
    """把上一帧对齐到本次采样的尺寸（换分辨率/窗口被拉过时会发生）。"""
    if prev is None or getattr(prev, 'size', 0) == 0:
        return None
    if prev.shape[:2] == cur.shape[:2]:
        return prev
    try:
        return cv2.resize(prev, (cur.shape[1], cur.shape[0]),
                          interpolation=cv2.INTER_AREA)
    except Exception:
        return None


def make_pair(prev_bgr, cur_bgr, prev_time='', cur_time='', ratio=None):
    """把两次采样拼成一张对比图（左=上次，右=本次），返回 BGR ndarray。

    两块并排而不是上下叠：现场 ROI 多为横条（宽 3~6 倍于高），并排的图更宽
    更扁，放进报警弹窗和截图墙都不会把窗口撑得老高。
    左上角标时刻，右下角标差异比例，中间留 8px 深色缝，一眼能看出是两张图。
    """
    if cur_bgr is None or getattr(cur_bgr, 'size', 0) == 0:
        return None
    cur = cur_bgr
    prev = _fit(prev_bgr, cur)

    if prev is None:
        # 还没有上一次采样（刚开始监测就报警）：就存本次，但标清楚"无上一帧"
        canvas = np.full((cur.shape[0] + BAR_H, cur.shape[1], 3), BG, np.uint8)
        canvas[BAR_H:, :] = cur
        note = '本次采样 %s　（无上一次采样可对比）' % (cur_time or '')
        return _draw_labels(canvas, [(6, 5, note)])

    h, w = cur.shape[:2]
    canvas = np.full((h + BAR_H, w * 2 + GAP, 3), BG, np.uint8)
    canvas[BAR_H:, :w] = prev
    canvas[BAR_H:, w + GAP:] = cur
    # 两块各描一圈细边：纯黑背景上的深色 ROI 否则分不清边界在哪
    cv2.rectangle(canvas, (0, BAR_H), (w - 1, h + BAR_H - 1), BORDER, 1)
    cv2.rectangle(canvas, (w + GAP, BAR_H), (w * 2 + GAP - 1, h + BAR_H - 1),
                  BORDER, 1)
    labels = [(6, 5, '上次采样 %s' % (prev_time or '—')),
              (w + GAP + 6, 5, '本次采样 %s' % (cur_time or '—'))]
    canvas = _draw_labels(canvas, labels)
    if ratio is not None:
        try:
            txt = '差异 %.3f' % float(ratio)
            font = _font(15)
            tw = (font.getbbox(txt)[2] if font is not None else 9 * len(txt))
            x = max(6, w * 2 + GAP - tw - 10)
            canvas = _draw_labels(canvas, [(x, 5, txt)])
        except Exception:
            pass
    return canvas


def axis_box(bgr, max_side=260):
    """给小窗/自检用：把图缩到不太大的尺寸（保持比例）。"""
    if bgr is None or getattr(bgr, 'size', 0) == 0:
        return None
    h, w = bgr.shape[:2]
    k = min(1.0, float(max_side) / max(1, max(h, w)))
    if k >= 1.0:
        return bgr
    return cv2.resize(bgr, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
