# -*- coding: utf-8 -*-
"""抓屏时把本程序的窗口从画面里"隐掉"，并且露出它**后面**的真实画面。

为什么需要它
------------
AGC 上位机和本程序常常跑在同一台机器、同一块屏上（现场只有一台 AGC 主机）。
监视"屏幕上的某几块"时，本程序自己的窗口正好压在那些块上：

    · 判据吃到的其实是"自己的界面"，而界面每秒都在刷新 -> 真正的卡死被掩盖；
    · 屏幕上框的区域和画面里显示的内容对不上，值班看到的不是 AGC；
    · 报警现场截图里存下来的是本程序自己的样子，事后没法追溯。

`SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`（Win10 2004+）让窗口
对**所有**截屏接口隐身，且截图里露出的是窗口**后面**的真实图像。实测两点：

    1. 隐身前后同一点像素：先 [203,221,254] -> 窗口盖上 [255,0,255]
       -> 隐身后 [203,221,254]，即"原样露出下层"；
    2. 把被遮住的那一层改色（绿 -> 蓝），抓屏立刻跟着变，不是静止残影。

于是既"能看见监控画面"（软件里显示的就是真实屏幕），也不会"被自己挡住"
（判据永远看不到本程序）。

三条注意
--------
1. **只在监测中隐身**（start 打开、stop 关掉）。否则用系统截图工具截本程序时，
   截出来是一块"洞"，用户会以为软件坏了。
2. 隐身是按 **HWND** 生效的：窗口重建（改 windowFlags、切全屏、弹窗新开）会拿到
   新句柄，所以要定时巡检补齐——1.2 秒一轮，设过的按句柄跳过，开销可以忽略。
3. 桌面虚线框（ScreenFrame）自己就设了这个亲和性，巡检时必须**跳过**它：
   停掉监测时如果把它一起恢复，拖动边框就会出现在抓屏画面里，帧差会把
   "我在拖框"当成"画面在动"，卡死反而报不出来。
"""

import ctypes
import sys

from PySide6.QtCore import QObject, QTimer

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

_IS_WIN = (sys.platform == 'win32')
_user32 = None
if _IS_WIN:
    try:
        _user32 = ctypes.WinDLL('user32', use_last_error=True)
        _user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p,
                                                     ctypes.c_uint32]
        _user32.SetWindowDisplayAffinity.restype = ctypes.c_int
    except Exception:
        _user32 = None


def supported():
    """本机能不能用（Win10 2004 / build 19041 起才有）。"""
    return _user32 is not None


def set_affinity(hwnd, on):
    """给一个窗口设/撤"截屏隐身"，成功返回 True。"""
    if _user32 is None or not hwnd:
        return False
    try:
        return bool(_user32.SetWindowDisplayAffinity(
            ctypes.c_void_p(int(hwnd)),
            ctypes.c_uint32(WDA_EXCLUDEFROMCAPTURE if on else WDA_NONE)))
    except Exception:
        return False


def _is_frame(widget):
    """桌面虚线框自己管隐身，别让巡检把它改回去。"""
    try:
        from .screen_frame import ScreenFrame
        return isinstance(widget, ScreenFrame)
    except Exception:
        return False


class SelfHider(QObject):
    """监测期间让本进程的所有顶层窗口对截屏隐身。"""

    def __init__(self, parent=None, interval_ms=1200):
        super(SelfHider, self).__init__(parent)
        self._applied = set()       # 已经设成隐身的 hwnd
        self._ok = False
        self._timer = QTimer(self)
        self._timer.setInterval(max(300, int(interval_ms)))
        self._timer.timeout.connect(self._sweep)

    # ------------------------------------------------------------------
    def start(self):
        """开始隐身。返回 True 表示至少有一个窗口真的设上了。"""
        if _user32 is None:
            return False
        self._ok = False
        self._sweep()
        self._timer.start()
        return self._ok

    def stop(self):
        """撤销隐身。不调用它会留下"截图里缺一块"的怪现象。"""
        self._timer.stop()
        for hwnd in list(self._applied):
            set_affinity(hwnd, False)
        self._applied.clear()
        self._ok = False

    @property
    def active(self):
        return self._timer.isActive()

    # ------------------------------------------------------------------
    def _sweep(self):
        from PySide6.QtWidgets import QApplication
        for w in QApplication.topLevelWidgets():
            try:
                if not w.isVisible() or _is_frame(w):
                    continue
                hwnd = int(w.winId())
            except Exception:
                continue
            if not hwnd or hwnd in self._applied:
                continue
            if set_affinity(hwnd, True):
                self._applied.add(hwnd)
                self._ok = True
