# -*- coding: utf-8 -*-
"""检查"桌面虚线框"会不会被截进监测画面。

为什么值得单独验一次
--------------------
框选完留在屏幕上的那道虚线框，如果被 ScreenSource 的整屏截图抓进去，
帧差判据就会把"框在动"当成"画面在动"——AGC 真卡死了反而报不出来。
实现上靠 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 让窗口对
所有截屏隐身，这是 Win10 2004 才有的能力。换一台机器、换一个系统、
或者以远程桌面/某些虚拟显示卡运行时，结果可能不一样，所以留这个命令：

    ./.venv/Scripts/python.exe -m agc_watch.tools.frame_check

判定口径：在框所在的矩形内比较"显示框/隐藏框"两次抓屏。桌面别处可能有
时钟在跳、动画在播，所以只看框那块；差异像素接近基线（≤200）即视为隐身成功。
"""

import sys

import numpy as np
from PySide6.QtGui import QGuiApplication, QImage
from PySide6.QtWidgets import QApplication

from ..ui.screen_frame import ScreenFrame


def _grab(screen):
    pm = screen.grabWindow(0)
    img = pm.toImage().convertToFormat(QImage.Format_RGB888)
    w, h = img.width(), img.height()
    ptr = img.constBits()
    row = np.frombuffer(bytes(ptr), np.uint8).reshape(h, img.bytesPerLine())
    return row[:, :w * 3].reshape(h, w, 3).copy()


def _diff(a, b):
    n = min(a.shape[0], b.shape[0])
    m = min(a.shape[1], b.shape[1])
    d = np.abs(a[:n, :m].astype(np.int16) - b[:n, :m].astype(np.int16)) > 12
    return d.any(axis=2)


def main(argv=None):
    app = QApplication.instance() or QApplication(argv or sys.argv[:1])
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        print('没有可用的显示器')
        return 1
    geo = screen.geometry()
    rect = [0.30, 0.35, 0.40, 0.22]
    fr = ScreenFrame('check', rect, geo)
    fr.set_running(True)

    a = _grab(screen)
    b = _grab(screen)                 # 两次都不带框：桌面自身的噪声基线
    for _ in range(20):
        app.processEvents()
    fr.show()
    for _ in range(30):
        app.processEvents()
    c = _grab(screen)
    fr.hide()
    app.processEvents()

    print('显示器 %dx%d，框位置 %s' % (geo.width(), geo.height(),
                                      fr.geometry().getRect()))
    print('截屏排除调用成功：%s' % ('是' if fr._hidden_from_capture else '否（系统不支持，会降级）'))

    g = fr.geometry()
    ys = slice(max(0, g.y() - 2), g.y() + g.height() + 2)
    xs = slice(max(0, g.x() - 2), g.x() + g.width() + 2)
    base = int(_diff(a, b)[ys, xs].sum())
    show = int(_diff(b, c)[ys, xs].sum())
    print('框区域内差异：基线 %d 像素，显示框后 %d 像素' % (base, show))
    if show <= base + 200:
        print('结论：框没有被截进画面，帧差判据不受影响（PASS）')
        ok = True
    else:
        print('结论：框被截进了画面（FAIL）。'
              '这台机器上拖动框的几秒内不判卡死，其余时间不受影响；'
              '可以关掉侧栏「桌面上留边框」改用纯配置。')
        ok = False
    fr.deleteLater()
    app.processEvents()
    return 0 if ok else 2


if __name__ == '__main__':
    sys.exit(main())
