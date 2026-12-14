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
   新句柄，所以要补齐——**新窗口一 show 就立刻设**（QEvent.Show 事件过滤器），
   另留 0.6 秒一轮的巡检兜底（有些窗口不经过 Show，例如被系统重建的）。
   早先只有 1.2 秒巡检，现场看到的就是"打开设置弹窗时监控画面干扰 1 秒左右"：
   从弹窗出现到下一轮巡检之间，它老老实实被截进了画面。
3. 桌面虚线框（ScreenFrame）自己就设了这个亲和性，巡检时必须**跳过**它：
   停掉监测时如果把它一起恢复，拖动边框就会出现在抓屏画面里，帧差会把
   "我在拖框"当成"画面在动"，卡死反而报不出来。
4. 告警弹窗（AlarmDialog）**必须跳过**：被隐身之后它在任何截图里都只剩
   一个白框（标题栏在、内容空白），现场当成"白屏弹窗"报障；而这个窗口
   恰恰是值班要截图留证的。它出现时已经有告警，位置也会避开桌面采集区域。
"""

import ctypes
import sys

from PySide6.QtCore import QEvent, QObject, QTimer, Qt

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


def _must_show(widget):
    """**必须能被看见、被截图**的窗口：告警弹窗。

    对它隐身的代价实测过：一旦设了 WDA_EXCLUDEFROMCAPTURE，任何截图
    （微信截图、系统截图、PrintScreen）里它都只剩一个白框，标题栏在、
    内容是白的。现场看到的就是"弹出一个白屏的异常通知"，以为软件坏了
    ——而这个窗口恰恰是值班要截下来留证的。

    判据那边不会因此被干扰：弹窗只在报警时出现，且位置会避开桌面采集
    区域（见 AlarmDialog.set_avoid_rects）。
    """
    try:
        from .alarm_dialog import AlarmDialog
        return isinstance(widget, AlarmDialog)
    except Exception:
        return False


class SelfHider(QObject):
    """监测期间让本进程的所有顶层窗口对截屏隐身。"""

    def __init__(self, parent=None, interval_ms=600):
        super(SelfHider, self).__init__(parent)
        self._applied = set()       # 已经设成隐身的 hwnd
        self._ok = False
        self._timer = QTimer(self)
        self._timer.setInterval(max(200, int(interval_ms)))
        self._timer.timeout.connect(self._sweep)

    # ------------------------------------------------------------------
    def start(self):
        """开始隐身。返回 True 表示至少有一个窗口真的设上了。"""
        if _user32 is None:
            return False
        self._ok = False
        app = _app()
        if app is not None:
            app.installEventFilter(self)
        self._sweep()
        self._timer.start()
        return self._ok

    def stop(self):
        """撤销隐身。不调用它会留下"截图里缺一块"的怪现象。"""
        self._timer.stop()
        app = _app()
        if app is not None:
            app.removeEventFilter(self)
        for hwnd in list(self._applied):
            set_affinity(hwnd, False)
        self._applied.clear()
        self._ok = False

    @property
    def active(self):
        return self._timer.isActive()

    # ------------------------------------------------------------------
    def eventFilter(self, obj, ev):
        """新窗口一 show 就立刻隐身，不等巡检。

        现场反馈"打开参数设置这类弹窗时，监控画面会干扰 1 秒左右"——那 1 秒
        就是从弹窗 show 到下一轮巡检之间的空窗，窗口被结结实实截进了画面。
        这里在 Show 事件里直接设，空窗缩到一帧以内。
        """
        if ev.type() == QEvent.Show and self.active:
            try:
                from PySide6.QtWidgets import QWidget
                if isinstance(obj, QWidget):
                    self._harden(obj)
            except Exception:
                pass
        return False            # 不拦截，正常派发

    def _harden(self, w):
        """给一个刚出现的窗口补设隐身。窗口已销毁时静默跳过。"""
        try:
            if not w.isVisible() or _is_frame(w) or _must_show(w):
                return
            if not (w.windowFlags() & Qt.Window):
                return
            hwnd = int(w.winId())
        except Exception:
            return
        if not hwnd or hwnd in self._applied:
            return
        if set_affinity(hwnd, True):
            self._applied.add(hwnd)
            self._ok = True

    def _sweep(self):
        for w in _top_level_widgets():
            self._harden(w)


def _app():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance()


def _top_level_widgets():
    app = _app()
    return app.topLevelWidgets() if app is not None else []
