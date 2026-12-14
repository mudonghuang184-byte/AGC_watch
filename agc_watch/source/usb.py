# -*- coding: utf-8 -*-
"""OpenCV 采集源：USB 摄像头、网络流共用一套抓帧循环。

USB 摄像头在 Windows 上有两处必须显式设置，否则必然踩坑：
1. 视频格式 MJPG —— USB 2.0 带宽下 1080p 走 YUY2 只能跑到约 5fps，会严重丢帧；
2. 后端 CAP_DSHOW —— DirectShow 的分辨率设置和延迟都比默认 MSMF 可控。

网络流（RTSP/HTTP）走 FFMPEG 后端，并强制 TCP 传输：UDP 丢包会产生花屏帧，
被帧差判据误判成"画面在变"从而漏报。
"""

import os
import threading

import cv2

from .base import FrameSource, LatestFrame

# FFmpeg 抓流统一选项：TCP 传输（UDP 花屏会被帧差误判成"画面在变"）
# + 5 秒 socket 超时（连不上快速失败，而不是默认卡满 30 秒像"打不开"）。
# OpenCV 约定多组选项用 "|" 分隔，stimeout 单位微秒。
FFMPEG_OPTIONS = 'rtsp_transport;tcp|stimeout;5000000'


def apply_ffmpeg_options():
    """让本进程所有 FFmpeg 抓流统一用 TCP + 超时。供网络流采集与测试连接共用。"""
    os.environ['OPENCV_FFMPEG_CAPTURE_OPTIONS'] = FFMPEG_OPTIONS


class CaptureSource(FrameSource):
    kind = 'usb'
    title = '摄像头'

    def __init__(self, target=0, backend=None, width=1920, height=1080,
                 fps=10, mjpg=True):
        self.target = target
        self.backend = backend
        self.width = int(width)
        self.height = int(height)
        self.fps = int(fps)
        self.mjpg = bool(mjpg)
        self.latest = LatestFrame()
        self._cap = None
        self._thread = None
        self._stop = threading.Event()
        self.note = ''
        self._fails = 0
        self._size = (0, 0)

    # ------------------------------------------------------------------
    def _open(self):
        target = self.target
        if isinstance(target, str):
            apply_ffmpeg_options()
            urls = getattr(self, '_url_candidates', None) or (target,)
            attempts = [(url, cv2.CAP_FFMPEG) for url in urls] + [(target,)]
        else:
            backend = self.backend if self.backend is not None else cv2.CAP_DSHOW
            attempts = [(int(target), backend)]
            if self.backend is not None:
                attempts.append((int(target),))

        for args in attempts:
            if self._stop.is_set():
                break
            cap = cv2.VideoCapture(*args)
            try:
                if not cap.isOpened() or self._stop.is_set():
                    continue
                if not isinstance(target, str):
                    if self.mjpg:
                        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
                    cap.set(cv2.CAP_PROP_FPS, self.fps)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                # 只有完全打开的设备才移交给读取循环。
                opened, cap = cap, None
                return opened
            finally:
                if cap is not None:
                    cap.release()
        return None

    def _loop(self):
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self._cap = self._open()
                if self._cap is None:
                    self.note = '无法打开采集设备，请检查连接和设备占用'
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                backoff = 1.0
                self._fails = 0
                while not self._stop.is_set():
                    ok, frame = self._cap.read()
                    if self._stop.is_set():
                        break
                    if ok and frame is not None:
                        self.note = ''
                        self._fails = 0
                        self._size = (frame.shape[1], frame.shape[0])
                        self.latest.put(frame)
                    else:
                        self._fails += 1
                        if self._fails >= 3:
                            self.note = '连续取帧失败，正在重新连接采集设备'
                            break
                        self._stop.wait(0.2)
            except (cv2.error, OSError, RuntimeError, ValueError):
                self.note = '采集异常，正在重连，请检查设备或网络'
            finally:
                self.latest.put(None, 0.0)
                if self._cap is not None:
                    try:
                        self._cap.release()
                    except (cv2.error, OSError, RuntimeError):
                        self.note = '无法释放采集设备，请关闭程序后检查设备'
                        self._stop.set()
                    else:
                        self._cap = None
            if not self._stop.is_set():
                self._stop.wait(0.2)

    # ------------------------------------------------------------------
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            if self._stop.is_set():
                raise RuntimeError('采集设备尚未停止，请稍后再试')
            return self
        if self._cap is not None:
            raise RuntimeError('采集设备尚未释放，请关闭程序后检查设备')
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name='capture', daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout=3.0):
        self._stop.set()
        if self._thread is not None:
            if self._thread.is_alive():
                self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                return False
            self._thread = None
        return self._cap is None

    def read(self):
        return self.latest.get()

    def describe(self):
        if isinstance(self.target, str):
            return '网络流'
        return '摄像头 #%s %dx%d' % (self.target, self._size[0], self._size[1])

    @property
    def age(self):
        return self.latest.age()


class UsbCamera(CaptureSource):
    kind = 'usb'
    title = '摄像头'

    def __init__(self, index=0, width=1920, height=1080, fps=10, backend=None):
        super(UsbCamera, self).__init__(index, backend=backend, width=width,
                                        height=height, fps=fps, mjpg=True)
