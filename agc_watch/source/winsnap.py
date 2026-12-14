# -*- coding: utf-8 -*-
"""Windows 窗口抓取：列出可见窗口、按句柄抓窗口画面。

为什么需要它：
    "桌面画面"来源默认抓整个显示器，AGC 客户端旁边只要开了别的软件
    （浏览器、微信、甚至本程序自己的窗口），整屏里就全是无关画面，
    框选时很容易框到别人的窗格上，判据也会被这些窗口的刷新干扰。
    现场真正想看的是"AGC 这个窗口"或"屏幕上这一小块"。

两条路径：
    1. 指定窗口：PrintWindow(PW_RENDERFULLCONTENT) 直接从窗口取图。
       好处是被别的窗口挡住也不影响——整屏截图做不到这一点。
    2. 框选区域：由界面层拿到整屏图后按 0~1 比例裁剪（见 screen.py）。

约束：
    · 只用 ctypes 调 user32/gdi32，不引入 pywin32 这类额外依赖；
    · 非 Windows 平台一律返回空列表 / None；
    · PrintWindow 返回全黑时按失败处理，不能改用可能抓到遮挡物的整屏裁切。
"""

import ctypes
import os
import sys
from contextlib import ExitStack

import numpy as np

IS_WINDOWS = (sys.platform == 'win32')

# PW_RENDERFULLCONTENT：Win8.1 起支持，能抓到部分用 DWM 合成的窗口内容。
# 不传这个标志时，Minimized/被遮挡/带硬件加速的窗口经常直接返回全黑。
_PW_RENDERFULLCONTENT = 0x00000002
_DWMWA_CLOAKED = 14
_MAX_WINDOW_PIXELS = 4096 * 4096  # 单个 32 位位图最多 64 MiB，保留原始分辨率

if IS_WINDOWS:
    _user32 = ctypes.WinDLL('user32', use_last_error=True)
    _gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
    _dwmapi = None
    try:
        _dwmapi = ctypes.WinDLL('dwmapi', use_last_error=True)
    except OSError:
        pass

    class _RECT(ctypes.Structure):
        _fields_ = [('left', ctypes.c_long), ('top', ctypes.c_long),
                    ('right', ctypes.c_long), ('bottom', ctypes.c_long)]

    class _BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [('biSize', ctypes.c_uint32), ('biWidth', ctypes.c_int32),
                    ('biHeight', ctypes.c_int32), ('biPlanes', ctypes.c_uint16),
                    ('biBitCount', ctypes.c_uint16),
                    ('biCompression', ctypes.c_uint32),
                    ('biSizeImage', ctypes.c_uint32),
                    ('biXPelsPerMeter', ctypes.c_int32),
                    ('biYPelsPerMeter', ctypes.c_int32),
                    ('biClrUsed', ctypes.c_uint32),
                    ('biClrImportant', ctypes.c_uint32)]

    class _BITMAPINFO(ctypes.Structure):
        _fields_ = [('bmiHeader', _BITMAPINFOHEADER),
                    ('bmiColors', ctypes.c_uint32 * 3)]

    _user32.GetWindowDC.restype = ctypes.c_void_p
    _user32.GetWindowDC.argtypes = [ctypes.c_void_p]
    _user32.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
    _user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_RECT)]
    _user32.IsWindow.argtypes = [ctypes.c_void_p]
    _user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    _user32.IsIconic.argtypes = [ctypes.c_void_p]
    _user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    _user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                       ctypes.c_int]
    _user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    _user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                                 ctypes.POINTER(ctypes.c_uint32)]
    _gdi32.CreateCompatibleDC.restype = ctypes.c_void_p
    _gdi32.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    _gdi32.CreateCompatibleBitmap.restype = ctypes.c_void_p
    _gdi32.CreateCompatibleBitmap.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                              ctypes.c_int]
    _gdi32.SelectObject.restype = ctypes.c_void_p
    _gdi32.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    _gdi32.DeleteObject.argtypes = [ctypes.c_void_p]
    _gdi32.DeleteDC.argtypes = [ctypes.c_void_p]
    _gdi32.GetDIBits.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                 ctypes.c_uint, ctypes.c_void_p,
                                 ctypes.POINTER(_BITMAPINFO), ctypes.c_uint]

_GA_ROOT = 2


# ----------------------------------------------------------------------
def list_windows(min_w=160, min_h=90, skip_own=True):
    """列出可抓取的顶层窗口，返回 [{'hwnd','pid','title','w','h'}]。

    过滤掉：不可见、无标题、被 DWM 隐藏（UWP 幽灵窗口）、尺寸过小的工具窗口。
    skip_own=True 时排除本进程自己的窗口——把自己的界面抓进来当监控源，
    是几乎不会有人想要的误选。
    """
    if not IS_WINDOWS:
        return []
    out = []
    own = os.getpid()

    def _enum(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            n = _user32.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 2)
            _user32.GetWindowTextW(hwnd, buf, n + 2)
            title = (buf.value or '').strip()
            if not title:
                return True
            if _is_cloaked(hwnd):
                return True
            r = _RECT()
            if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
                return True
            w, h = r.right - r.left, r.bottom - r.top
            if w < min_w or h < min_h:
                return True
            pid = window_pid(hwnd)
            if not pid or (skip_own and pid == own):
                return True
            out.append({'hwnd': int(hwnd), 'pid': pid, 'title': title, 'w': w, 'h': h,
                        'x': r.left, 'y': r.top})
        except Exception:
            pass
        return True

    cb = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p,
                            ctypes.c_void_p)(_enum)
    _user32.EnumWindows.argtypes = [type(cb), ctypes.c_void_p]
    try:
        _user32.EnumWindows(cb, 0)
    except Exception:
        return []
    out.sort(key=lambda d: d['title'])
    return out


def window_pid(hwnd):
    if not IS_WINDOWS or not hwnd:
        return 0
    pid = ctypes.c_uint32(0)
    if not _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return 0
    return pid.value


def _is_cloaked(hwnd):
    if _dwmapi is None:
        return False
    try:
        val = ctypes.c_int(0)
        hr = _dwmapi.DwmGetWindowAttribute(ctypes.c_void_p(hwnd),
                                           ctypes.c_uint(_DWMWA_CLOAKED),
                                           ctypes.byref(val), ctypes.sizeof(val))
        return hr == 0 and val.value != 0
    except Exception:
        return False


# ----------------------------------------------------------------------
def is_window(hwnd):
    if not IS_WINDOWS or not hwnd:
        return False
    try:
        return bool(_user32.IsWindow(hwnd) and _user32.IsWindowVisible(hwnd)
                    and not _user32.IsIconic(hwnd) and not _is_cloaked(hwnd))
    except Exception:
        return False


def window_rect(hwnd):
    """返回窗口在屏幕上的物理像素 (x, y, w, h)，取不到返回 None。"""
    if not IS_WINDOWS or not hwnd:
        return None
    try:
        r = _RECT()
        if not _user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(r)):
            return None
        return (int(r.left), int(r.top),
                int(r.right - r.left), int(r.bottom - r.top))
    except Exception:
        return None


def window_title(hwnd):
    if not IS_WINDOWS or not hwnd:
        return ''
    try:
        n = _user32.GetWindowTextLengthW(ctypes.c_void_p(int(hwnd)))
        if n <= 0:
            return ''
        buf = ctypes.create_unicode_buffer(n + 2)
        _user32.GetWindowTextW(ctypes.c_void_p(int(hwnd)), buf, n + 2)
        return (buf.value or '').strip()
    except Exception:
        return ''


def matches_window(hwnd, pid, title):
    """仅认可用户选择的身份；旧配置没有 PID 时需要重选。"""
    return (hwnd > 0 and pid > 0 and pid != os.getpid() and bool(title)
            and is_window(hwnd) and window_pid(hwnd) == pid and window_title(hwnd) == title)


def find_by_title(title):
    """只返回唯一同名的外部窗口；不能据此替代用户确认的身份。"""
    key = (title or '').strip()
    if not key:
        return 0
    matches = [w['hwnd'] for w in list_windows(min_w=80, min_h=40) if w['title'] == key]
    return matches[0] if len(matches) == 1 else 0


# ----------------------------------------------------------------------
def grab_window(hwnd):
    """抓指定窗口，返回 BGR ndarray；失败/全黑返回 None。

    注意返回的是"窗口整体"（含标题栏边框），和用户视觉上的窗口一致。
    全黑判断很重要：某些硬件加速窗口 PrintWindow 会返回一张纯黑图，
    如果不识别，判据会一直把"纯黑"当遮挡，界面上却看着"抓成功了"。
    """
    if not IS_WINDOWS or not hwnd or not is_window(hwnd):
        return None
    rect = window_rect(hwnd)
    if not rect or rect[2] <= 0 or rect[3] <= 0:
        return None
    w, h = rect[2], rect[3]
    if w * h > _MAX_WINDOW_PIXELS:
        return None

    hdc_win = _user32.GetWindowDC(ctypes.c_void_p(int(hwnd)))
    if not hdc_win:
        return None
    cleanup = ExitStack()
    try:
        cleanup.callback(_user32.ReleaseDC, ctypes.c_void_p(hwnd), ctypes.c_void_p(hdc_win))
        hdc_mem = _gdi32.CreateCompatibleDC(ctypes.c_void_p(hdc_win))
        if not hdc_mem:
            return None
        cleanup.callback(_gdi32.DeleteDC, ctypes.c_void_p(hdc_mem))
        hbmp = _gdi32.CreateCompatibleBitmap(ctypes.c_void_p(hdc_win), w, h)
        if not hbmp:
            return None
        cleanup.callback(_gdi32.DeleteObject, ctypes.c_void_p(hbmp))
        old = _gdi32.SelectObject(ctypes.c_void_p(hdc_mem), ctypes.c_void_p(hbmp))
        if not old:
            return None
        cleanup.callback(_gdi32.SelectObject, ctypes.c_void_p(hdc_mem), ctypes.c_void_p(old))
        ok = _user32.PrintWindow(ctypes.c_void_p(int(hwnd)),
                                 ctypes.c_void_p(hdc_mem), _PW_RENDERFULLCONTENT)
        if not ok:
            return None

        bi = _BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = w
        bi.bmiHeader.biHeight = -h        # 负数 = 自上而下，省一次翻转
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = 0    # BI_RGB
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = _gdi32.GetDIBits(ctypes.c_void_p(hdc_mem), ctypes.c_void_p(hbmp),
                                 0, h, buf, ctypes.byref(bi), 0)
        if lines != h:
            return None
        arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 4)
        bgr = np.ascontiguousarray(arr[:, :, :3])
    except Exception:
        return None
    finally:
        cleanup.close()

    # 纯黑/近纯黑：PrintWindow 没抓到内容（硬件加速或最小化），当作失败
    if float(bgr.mean()) < 4.0 and float(bgr.std()) < 2.0:
        return None
    return bgr
