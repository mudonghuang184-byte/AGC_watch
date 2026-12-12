# -*- coding: utf-8 -*-
"""桌面画面采集：抓本机屏幕（整个显示器 / 屏上框的若干块 / 指定的某个窗口）。

适用场景：AGC 客户端就装在这台机器上（或通过远程桌面窗口显示），
不需要额外摄像头，直接把"桌面软件画面"当数据源。

三种模式（config.source.screen.mode）：
    full     抓整个显示器。最省事，但旁边开了别的软件时，整屏里全是无关画面。
    regions  只监视屏幕上框出来的若干块。**框的每一块就是一个任务**，
             软件里按区域分屏显示这几块（每块一个小窗），只出现框选的画面，
             别的软件完全不进画面；框是 0~1 比例，换分辨率/换显示器都不失效
             （见 ui/screen_pick.py，可连续框多块）。
             注意：采集帧仍是整屏原帧，不裁不拼——每块的判定按它自己的
             整屏坐标裁，拿到的就是那块的原始像素（见 source/canvas.py）。
    window   只抓指定的某个窗口。被别的窗口挡住也不受影响（PrintWindow），
             适合"不想逐块框、只想盯着 AGC 窗口"的场合。
             hwnd 在程序重启后会变，因此同时存窗口标题，句柄失效时按标题重绑。

实现说明：
    整屏/区域用 QScreen.grabWindow，不引入 PySide6 之外的依赖；
    窗口用 ctypes 调 PrintWindow（见 source/winsnap.py）。
    QTimer 必须在有事件循环的线程里创建，所以本来源的 start() 只能在
    主线程调用（MainWindow 负责），工作线程只从 latest 缓存取帧。
"""

import cv2
import numpy as np

from . import canvas, winsnap
from .base import FrameSource, LatestFrame


class ScreenSource(FrameSource):
    kind = 'screen'
    title = '桌面画面'

    def __init__(self, index=0, interval=0.2, mode='full', rect=None,
                 regions=None, hwnd=0, title=''):
        self.index = int(index)
        self.interval = max(0.05, float(interval))
        self.rect = self._norm_rect(rect)
        # 旧配置里只有一块（mode='region' + rect）：等价于"只有一块的区域"
        if mode == 'region':
            mode = 'regions'
            if not regions and self.rect:
                regions = [self.rect]
        self.regions = canvas.clean_regions(regions)
        if not self.regions and self.rect:
            self.regions = [self.rect]
        if mode == 'regions' and not self.regions:
            mode = 'full'          # 一块都没框就别抓空图，退回整屏
        self.mode = mode if mode in ('full', 'regions', 'window') else 'full'
        self.hwnd = int(hwnd or 0)
        self.window_title = (title or '').strip()
        self.latest = LatestFrame()
        self.note = ''            # 抓不到时的原因，界面/状态栏会显示
        self._timer = None
        self._w = 0
        self._h = 0
        self._fails = 0

    # ------------------------------------------------------------------
    @staticmethod
    def _norm_rect(rect):
        """区域一律存 0~1 比例：换分辨率、换显示器都不用改配置。"""
        return canvas.clean_rect(rect)

    # ------------------------------------------------------------------
    def start(self):
        if self._timer is not None:
            return self
        from PySide6.QtCore import QTimer
        self._timer = QTimer()
        self._timer.setInterval(int(self.interval * 1000))
        self._timer.timeout.connect(self._grab)
        self._timer.start()
        return self

    def stop(self):
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    # ------------------------------------------------------------------
    def _grab(self):
        if self.mode == 'window':
            frame = self._grab_window()
        else:
            frame = self._grab_screen()
        if frame is None or frame.size == 0:
            self._fails += 1
            return
        self._fails = 0
        self.note = ''
        self._h, self._w = frame.shape[0], frame.shape[1]
        self.latest.put(frame)

    # ------------------------------------------------------------------
    def _grab_screen(self):
        """抓显示器。

        regions 模式也抓整屏：区域只是"要看哪几块"的说明，不是一张新图。
        判定端按每块区域自己的整屏坐标裁，显示端按同样的坐标分屏——
        两边吃的是同一帧里的同一批像素，不会对不上。
        """
        from PySide6.QtGui import QGuiApplication, QImage
        screens = QGuiApplication.screens()
        if not screens:
            self.note = '找不到显示器'
            return None
        scr = screens[self.index] if self.index < len(screens) else screens[0]
        pm = scr.grabWindow(0)
        if pm.isNull():
            self.note = '抓屏失败（可能被系统限制）'
            return None
        img = pm.toImage().convertToFormat(QImage.Format_RGB888)
        w, h = img.width(), img.height()
        stride = img.bytesPerLine()
        buf = np.frombuffer(img.bits(), dtype=np.uint8)
        if buf.size < stride * h:
            self.note = '抓屏数据长度异常'
            return None
        arr = buf.reshape(h, stride)[:, :w * 3].reshape(h, w, 3)
        frame = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
        if self.mode == 'region' and self.rect:
            # 只可能是老配置漏迁移，兜一手：单块裁图
            frame = self._crop(frame, self.rect)
        return frame

    @staticmethod
    def _crop(frame, rect):
        return canvas.crop_rect(frame, rect)

    def region_rects(self):
        """各块区域在整屏上的 0~1 位置——任务框与分屏显示都用这套坐标。"""
        return canvas.clean_regions(self.regions)

    # ------------------------------------------------------------------
    def _grab_window(self):
        hwnd = self.hwnd
        if not winsnap.is_window(hwnd):
            # 句柄失效（程序重启/窗口重开）：按标题重新绑定一次
            alt = winsnap.find_by_title(self.window_title)
            if not alt:
                self.note = ('没找到窗口「%s」，可能已关闭或最小化'
                             % (self.window_title or '未指定'))
                return None
            hwnd = self.hwnd = alt
        frame = winsnap.grab_window(hwnd)
        if frame is None:
            frame = self._grab_window_via_screen(hwnd)
            if frame is None:
                self.note = '该窗口不支持直接抓取（可能是硬件加速渲染）'
                return None
            self.note = ''
        self.window_title = self.window_title or winsnap.window_title(hwnd)
        return frame

    def _grab_window_via_screen(self, hwnd):
        """退路：整屏截图后按窗口位置裁一块。

        窗口被别的窗口挡住时这里会裁到遮挡物，所以只当退路用。
        坐标换算：GetWindowRect 给的是物理像素，QScreen.geometry 给的是逻辑
        像素，两者差一个 devicePixelRatio；这里按"该屏幕在物理坐标里的范围"
        做一次比例映射，混合 DPI 的多屏也能对准。
        """
        from PySide6.QtGui import QGuiApplication, QImage
        r = winsnap.window_rect(hwnd)
        if not r:
            return None
        rx, ry, rw, rh = r
        cx, cy = rx + rw / 2.0, ry + rh / 2.0
        for scr in QGuiApplication.screens():
            g = scr.geometry()
            d = float(scr.devicePixelRatio() or 1.0)
            pl, pt = g.left() * d, g.top() * d
            pw, ph = g.width() * d, g.height() * d
            if not (pl <= cx < pl + pw and pt <= cy < pt + ph):
                continue
            pm = scr.grabWindow(0)
            if pm.isNull():
                return None
            img = pm.toImage().convertToFormat(QImage.Format_RGB888)
            iw, ih = img.width(), img.height()
            stride = img.bytesPerLine()
            buf = np.frombuffer(img.bits(), dtype=np.uint8)
            if buf.size < stride * ih:
                return None
            arr = buf.reshape(ih, stride)[:, :iw * 3].reshape(ih, iw, 3)
            frame = cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
            sx, sy = iw / max(1.0, pw), ih / max(1.0, ph)
            x = int(round((rx - pl) * sx))
            y = int(round((ry - pt) * sy))
            w = max(1, int(round(rw * sx)))
            h = max(1, int(round(rh * sy)))
            x = max(0, min(x, frame.shape[1] - 1))
            y = max(0, min(y, frame.shape[0] - 1))
            return frame[y:y + min(h, frame.shape[0] - y),
                         x:x + min(w, frame.shape[1] - x)].copy()
        return None

    # ------------------------------------------------------------------
    def read(self):
        return self.latest.get()

    def describe(self):
        if self.mode == 'window':
            name = self.window_title or ('窗口 %s' % self.hwnd)
            if len(name) > 22:
                name = name[:21] + '…'
            return ('窗口「%s」 %dx%d' % (name, self._w, self._h) if self._w
                    else '窗口「%s」（未抓取）' % name)
        if self.mode == 'regions' and self.regions:
            n = len(self.regions)
            area = sum(r[2] * r[3] for r in self.regions)
            if self._w:
                return ('桌面 %d 块区域 %dx%d（占屏 %.0f%%）'
                        % (n, self._w, self._h, area * 100))
            return '桌面 %d 块区域（占屏 %.0f%%，未抓取）' % (n, area * 100)
        return '桌面画面 %dx%d' % (self._w, self._h) if self._w else '桌面画面（未抓取）'

    @property
    def age(self):
        return self.latest.age()
