# -*- coding: utf-8 -*-
"""显示链路的两块基础件：高质量缩放 + 16:9 舞台。

为什么不用 Qt 自带的缩放
------------------------
`QPainter.SmoothPixmapTransform` 本质就是双线性插值，两个方向都不划算：

* **缩小**（1080p 画面塞进八百多像素宽）之前不做低通，高频细节直接混叠成
  噪点，文字边缘出现脏边和锯齿——现场反馈"画面不清楚"，有相当一部分来自这里，
  并不是采集端糊了（采集与判据吃的都是原始分辨率，一次降采样都没有）。
* **放大**（把几十像素宽的 ROI 放大成一张卡片）只是线性插值，笔画发软发糊。

cv2 的 `INTER_AREA` 是盒式平均，缩小时最干净；`INTER_CUBIC` 放大时边缘更锐、
又不像 LANCZOS 那样容易在深底小红字上过冲出白边。所以按比例自动二选一。

高分屏还要注意一件事：**必须按 devicePixelRatio 直接缩到物理像素**，再用
`setDevicePixelRatio()` 1:1 贴上去。否则 Qt 会把我们缩好的图按逻辑尺寸再
双线性放大一次，前面做的高质量缩放等于白做。
"""

import cv2
import numpy as np
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QSizePolicy, QWidget


def scale_image(img, tw, th):
    """把 QImage 高质量缩放到 tw×th 像素（物理像素），返回新图。

    尺寸本来就已经是 tw×th 时原样返回，省掉一次无用的重采样。
    """
    if img is None or img.isNull() or tw <= 0 or th <= 0:
        return None
    if img.width() == tw and img.height() == th:
        return img

    src = img
    if src.format() != QImage.Format_RGB888:
        src = src.convertToFormat(QImage.Format_RGB888)
    w, h = src.width(), src.height()
    stride = src.bytesPerLine()
    buf = np.frombuffer(src.bits(), dtype=np.uint8)
    if buf.size < stride * h:
        return img
    if stride == w * 3:
        arr = buf.reshape(h, w, 3)          # 行跨距正好等于 w*3，不用再拷一份
    else:
        arr = np.ascontiguousarray(
            buf.reshape(h, stride)[:, :w * 3].reshape(h, w, 3))

    shrink = (tw * th) < (w * h)
    if shrink and w > tw * 1.7 and h > th * 1.7:
        # 分两级：先用 INTER_AREA 做整数半尺寸降采样，再线性收尾到目标尺寸。
        # 原因是 cv2 在**整数倍**缩小时走 SIMD 快速路径（实测 1080p→540p 只要 9ms），
        # 一旦目标比例是 0.475 这种小数，同一条 AREA 路径要 31~47ms，
        # 30fps 回放光缩放就吃掉大半个核。两级合计 13~22ms，而且先降采样再插值
        # 保留了抗混叠，小字边缘不会出现摩尔纹。
        while w > tw * 1.7 and h > th * 1.7:
            hw = max(tw, (w + 1) // 2)
            hh = max(th, (h + 1) // 2)
            arr = cv2.resize(arr, (hw, hh), interpolation=cv2.INTER_AREA)
            w, h = hw, hh
        out = cv2.resize(arr, (tw, th), interpolation=cv2.INTER_LINEAR)
    elif shrink:
        out = cv2.resize(arr, (tw, th), interpolation=cv2.INTER_AREA)
    else:
        out = cv2.resize(arr, (tw, th), interpolation=cv2.INTER_CUBIC)

    # tobytes() 出来的是独立的 bytes，QImage 再 copy 一份，避免悬空引用
    return QImage(out.tobytes(), tw, th, tw * 3,
                  QImage.Format_RGB888).copy()


class AspectBox(QWidget):
    """把一个子控件摆成固定宽高比（默认 16:9），居中且尽量大。

    为什么不用 `QSizePolicy.setHeightForWidth`：它要求父布局在方向上支持
    height-for-width，`QBoxLayout` 只在纵向支持、`QGridLayout` 根本不支持，
    而且子控件自己的 sizeHint/minimumSize 还会反过来干扰结果——实测会算出一个
    既不是 16:9、也不贴合可用区的奇怪尺寸。这里干脆接管子控件的几何：
    在可用区域里取最大的 16:9 矩形，子控件就放这么大、居中。

    这么做的直接好处是"画面永远不变形、也不会被拉成一条"，而且窗口一变高，
    画面立刻跟着变大（任务清单收起来的那一刻就能看到）。
    """

    def __init__(self, child=None, ratio=16.0 / 9.0, parent=None):
        super(AspectBox, self).__init__(parent)
        self._ratio = float(ratio)
        self._child = None
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumSize(160, 90)
        if child is not None:
            self.set_child(child)

    # ------------------------------------------------------------------
    def set_child(self, w):
        self._child = w
        w.setParent(self)
        # 子控件自己别设最小高度：它一旦大于算出来的 16:9 高度，setGeometry 会被
        # 顶到下限，画面就溢出这个盒子，边缘被父控件裁掉。
        w.setMinimumSize(0, 0)
        self._layout_child()

    def child(self):
        return self._child

    def ratio(self):
        return self._ratio

    def set_ratio(self, ratio):
        """按源画面比例改盒子比例（非 16:9 的视频源用它贴合成真实比例）。"""
        ratio = max(0.2, float(ratio))
        if abs(ratio - self._ratio) > 1e-4:
            self._ratio = ratio
            self._layout_child()

    # ------------------------------------------------------------------
    def resizeEvent(self, ev):
        super(AspectBox, self).resizeEvent(ev)
        self._layout_child()

    def _layout_child(self):
        if self._child is None:
            return
        w, h = self.width(), self.height()
        if w <= 1 or h <= 1:
            return
        if w / float(h) > self._ratio:      # 盒子更宽：高度是瓶颈
            ch = h
            cw = int(round(h * self._ratio))
        else:                                # 盒子更高：宽度是瓶颈
            cw = w
            ch = int(round(w / self._ratio))
        cw, ch = max(1, cw), max(1, ch)
        self._child.setGeometry((w - cw) // 2, (h - ch) // 2, cw, ch)
