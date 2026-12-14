# -*- coding: utf-8 -*-
"""应用图标：运行时用 QPainter 画，不依赖外部图片文件。

图形含义：深蓝方块 = 一块屏；中间白色显示器 = AGC 监控画面；
右上角红点 = 有异常需要盯。16px 下细节会糊，但"蓝块 + 白框 + 红点"
的轮廓仍能认出来，所以关键元素都放在大色块上。

assets/agc.ico 由 tools/make_icon.py 生成（同一套绘制代码），
打包成 exe 时用它当图标；源码运行时直接用 QIcon 现画，省得丢文件。
"""

import os
import struct

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QPointF, QRectF, Qt
from PySide6.QtGui import (QColor, QIcon, QLinearGradient, QPainter,
                           QPainterPath, QPen, QPixmap)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ICO_PATH = os.path.join(ROOT, 'assets', 'agc.ico')
PNG_PATH = os.path.join(ROOT, 'assets', 'agc_256.png')

SIZES = (16, 24, 32, 48, 64, 128, 256)


def tool_icon(name):
    """随程序分发的 Lucide 矢量图标，交给 Qt 按屏幕 DPI 绘制。"""
    return QIcon(os.path.join(os.path.dirname(__file__), 'icons', name + '.svg'))


def draw(size=256):
    """按给定边长绘制图标，返回 QPixmap（带透明边）。"""
    s = float(size)
    pm = QPixmap(int(s), int(s))
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.SmoothPixmapTransform, True)

    k = s / 256.0                    # 所有尺寸按 256 画布等比缩放

    # 底板：圆角方块 + 渐变
    body = QRectF(8 * k, 8 * k, 240 * k, 240 * k)
    grad = QLinearGradient(body.topLeft(), body.bottomRight())
    grad.setColorAt(0.0, QColor('#2C7BC8'))
    grad.setColorAt(1.0, QColor('#123E6E'))
    path = QPainterPath()
    path.addRoundedRect(body, 52 * k, 52 * k)
    p.setPen(Qt.NoPen)
    p.setBrush(grad)
    p.drawPath(path)

    white = QColor('#FFFFFF')

    # 显示器外框
    screen = QRectF(48 * k, 62 * k, 160 * k, 108 * k)
    p.setPen(QPen(white, 14 * k, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawRoundedRect(screen, 14 * k, 14 * k)

    # 屏幕里的心跳线（监测的语义）
    wave = QPainterPath(QPointF(66 * k, 118 * k))
    wave.lineTo(96 * k, 118 * k)
    wave.lineTo(112 * k, 92 * k)
    wave.lineTo(128 * k, 142 * k)
    wave.lineTo(146 * k, 112 * k)
    wave.lineTo(160 * k, 118 * k)
    wave.lineTo(190 * k, 118 * k)
    p.setPen(QPen(white, 11 * k, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawPath(wave)

    # 支架
    p.setPen(QPen(white, 14 * k, Qt.SolidLine, Qt.RoundCap))
    p.drawLine(QPointF(128 * k, 170 * k), QPointF(128 * k, 190 * k))
    p.drawLine(QPointF(96 * k, 194 * k), QPointF(160 * k, 194 * k))

    # 右上角报警点（留一圈底色描边，保证小尺寸也分得开）
    dot = QRectF(158 * k, 30 * k, 66 * k, 66 * k)
    p.setPen(QPen(QColor('#123E6E'), 10 * k))
    p.setBrush(QColor('#E5484D'))
    p.drawEllipse(dot)

    p.end()
    return pm


def build_icon():
    icon = QIcon()
    for size in SIZES:
        icon.addPixmap(draw(size))
    return icon


_ICON = None


def app_icon():
    """优先用生成的 ico（含多尺寸、系统缓存友好），没有就现画。"""
    global _ICON
    if _ICON is not None:
        return _ICON
    if os.path.exists(ICO_PATH):
        icon = QIcon(ICO_PATH)
        if not icon.isNull():
            _ICON = icon
            return _ICON
    _ICON = build_icon()
    return _ICON


# ----------------------------------------------------------------------
# 托盘图标：应用图标 + 右下角状态点
#
# 早前托盘只有一个纯色圆点（绿/红/灰），一眼看不出这是哪个程序，
# 现场机器上托盘里挤了十几个图标时尤其难找。现在底图换成应用图标，
# 状态仍用右下角的小圆点表达——"同一套图标、换个角标"，既能认出是谁，
# 又保留了原来"红 = 有异常、绿 = 监测中、灰 = 已停"的一眼判断。
_TRAY_CACHE = {}
_IDLE_CACHE = {}


def tray_icon(color='#8A8F98', size=64):
    """托盘图标：底色是应用图标，右下角叠一个状态点。"""
    key = (str(color), int(size))
    hit = _TRAY_CACHE.get(key)
    if hit is not None:
        return hit

    pm = draw(size)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    d = size * 0.42                      # 状态点直径
    x = size - d - size * 0.02
    y = size - d - size * 0.02
    # 白色描边：状态点压在蓝色图标上，不描一圈会糊在一起分不清
    p.setPen(QPen(QColor('#FFFFFF'), max(1.5, size * 0.07)))
    p.setBrush(QColor(color))
    p.drawEllipse(QRectF(x, y, d, d))
    p.end()

    icon = QIcon(pm)
    _TRAY_CACHE[key] = icon
    return icon


def idle_pixmap(size=256):
    """画面区"空态"用的大图标：直接按目标像素现画，别缩放 ico（会糊）。"""
    key = int(size)
    hit = _IDLE_CACHE.get(key)
    if hit is not None:
        return hit
    pm = draw(key)
    _IDLE_CACHE[key] = pm
    return pm


# ----------------------------------------------------------------------
def png_bytes(pixmap):
    # QBuffer() 不传 QByteArray：传临时对象只保留指针，Python 一回收就崩（实测段错误）
    buf = QBuffer()
    buf.open(QIODevice.WriteOnly)
    pixmap.save(buf, 'PNG')
    data = bytes(buf.data())
    buf.close()
    return data


def write_ico(path, pixmaps):
    """手写 ICO 容器：多张 PNG 直接塞进 ICO（Vista 起系统原生支持）。

    不引 Pillow 之类的依赖——只为存一个图标不值得多装一个库。
    """
    entries, blobs = b'', b''
    offset = 6 + 16 * len(pixmaps)
    for pm in pixmaps:
        data = png_bytes(pm)
        side = pm.width()
        dim = 0 if side >= 256 else side
        entries += struct.pack('<BBBBHHII', dim, dim, 0, 0, 1, 32,
                               len(data), offset)
        offset += len(data)
        blobs += data
    head = struct.pack('<HHH', 0, 1, len(pixmaps))
    d = os.path.dirname(path)
    if d and not os.path.isdir(d):
        os.makedirs(d)
    with open(path, 'wb') as f:
        f.write(head + entries + blobs)
    return path
