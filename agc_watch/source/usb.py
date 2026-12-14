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
import time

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
        self._running = False
        self._fails = 0
        self._size = (0, 0)

    # ------------------------------------------------------------------
    def _open(self):
        target = self.target
        if isinstance(target, str):
            # RTSP 走 TCP 避免丢包花屏；5 秒 socket 超时，连不上快速失败而非卡 30 秒。
            apply_ffmpeg_options()
            # 候选地址：规范化优先，原始写法兜底（少数设备只认原始写法）。
            for url in getattr(self, '_url_candidates', None) or (target,):
                cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
                if cap.isOpened():
                    return cap
                try:
                    cap.release()
                except Exception:
                    pass
            # 最后退回默认后端，兼容个别 FFmpeg 后端有问题的环境
            cap = cv2.VideoCapture(target)
            return cap if cap.isOpened() else None

        cap = cv2.VideoCapture(int(target), self.backend if self.backend is not None
                               else cv2.CAP_DSHOW)
        if not cap.isOpened() and self.backend is not None:
            cap = cv2.VideoCapture(int(target))   # 退回到默认后端
        if not cap.isOpened():
            return None

        if self.mjpg:
            try:
                cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            except Exception:
                pass
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        try:
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception:
            pass
        return cap

    def _loop(self):
        backoff = 1.0
        while self._running:
            if self._cap is None:
                self._cap = self._open()
                if self._cap is None:
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
                    continue
                backoff = 1.0
            ok, frame = self._cap.read()
            if ok and frame is not None:
                self._fails = 0
                self._size = (frame.shape[1], frame.shape[0])
                self.latest.put(frame)
            else:
                self._fails += 1
                if self._fails >= 3:
                    try:
                        self._cap.release()
                    except Exception:
                        pass
                    self._cap = None
                    self._fails = 0
                time.sleep(0.2)
        if self._cap is not None:
            try:
                self._cap.release()
            except Exception:
                pass
            self._cap = None

    # ------------------------------------------------------------------
    def start(self):
        if self._running:
            return self
        self._running = True
        self._thread = threading.Thread(target=self._loop, name='capture')
        self._thread.daemon = True
        self._thread.start()
        return self

    def stop(self):
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        self._thread = None

    def read(self):
        return self.latest.get()

    def describe(self):
        if isinstance(self.target, str):
            return '网络流 %s' % self.target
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
