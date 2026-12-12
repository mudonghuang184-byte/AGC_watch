# -*- coding: utf-8 -*-
"""ROI 裁剪与坐标归一化。

坐标一律用归一化比例 [x, y, w, h]（0~1）存储，只在裁剪时换算成像素。
这样改分辨率、缩放预览窗口、换摄像头都不会让已框好的 ROI 失效。
"""


def clamp_rect(rect):
    """裁掉越界部分，保证 x+w<=1、y+h<=1，防止裁剪出空图。"""
    x, y, w, h = [float(v) for v in rect]
    x = min(max(x, 0.0), 1.0)
    y = min(max(y, 0.0), 1.0)
    w = min(max(w, 0.0), 1.0 - x)
    h = min(max(h, 0.0), 1.0 - y)
    return [x, y, w, h]


def rect_to_px(rect, frame_w, frame_h, min_size=1):
    """归一化矩形 -> 像素矩形 (x1, y1, x2, y2)，至少 min_size 像素。"""
    x, y, w, h = clamp_rect(rect)
    x1 = int(round(x * frame_w))
    y1 = int(round(y * frame_h))
    x2 = int(round((x + w) * frame_w))
    y2 = int(round((y + h) * frame_h))
    if x2 - x1 < min_size:
        x2 = min(frame_w, x1 + min_size)
    if y2 - y1 < min_size:
        y2 = min(frame_h, y1 + min_size)
    return x1, y1, x2, y2


def crop(gray_or_bgr, rect):
    """按归一化矩形裁剪。传灰度图返回灰度，传彩图返回彩图。"""
    h, w = gray_or_bgr.shape[:2]
    x1, y1, x2, y2 = rect_to_px(rect, w, h, min_size=4)
    return gray_or_bgr[y1:y2, x1:x2]


def draw_rect(img, rect, color, thickness=2, label=None):
    """在预览图上画 ROI 框，便于框选与核对位置（需 BGR 图）。"""
    import cv2
    h, w = img.shape[:2]
    x1, y1, x2, y2 = rect_to_px(rect, w, h)
    cv2.rectangle(img, (x1, y1), (x2, y2), color, thickness)
    if label:
        cv2.putText(img, label, (x1, max(12, y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, color, 1, cv2.LINE_AA)
    return img
