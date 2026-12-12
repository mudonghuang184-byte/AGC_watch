# -*- coding: utf-8 -*-
"""采集来源的统一接口。

所有来源都实现 FrameSource：
    start()  启动（返回 self）
    read()   -> (frame_bgr, ts, seq)；无帧返回 (None, 0.0, seq)
    stop()   停止
    describe() 一行中文描述，显示在状态栏

这样做的好处是：判据层完全不知道画面从哪来。以后接微信机器人、
解码器、网络推流或桌面截屏，只要新写一个 FrameSource 子类，
其余代码一行不用改（见 source/__init__.py 的工厂）。
"""

import threading
import time


class LatestFrame(object):
    """容量为 1 的帧缓存，新帧直接覆盖旧帧。

    必须这样做的原因：若"读一帧算一帧"，一旦判据耗时波动，采集端缓冲会持续
    堆积，跑几小时后画面延迟可达数十秒——这类应用最常见的隐性故障。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None
        self._ts = 0.0
        self._seq = 0

    def put(self, frame, ts=None):
        with self._lock:
            self._frame = frame
            self._ts = time.time() if ts is None else float(ts)
            self._seq += 1

    def get(self):
        """返回 (frame, ts, seq)。frame 是副本，可安全在别的线程处理。"""
        with self._lock:
            if self._frame is None:
                return None, 0.0, self._seq
            return self._frame.copy(), self._ts, self._seq

    def age(self):
        with self._lock:
            if self._ts <= 0:
                return 0.0
            return max(0.0, time.time() - self._ts)


class FrameSource(object):
    """采集来源基类。子类至少要实现 read()。"""

    kind = 'base'
    title = '来源'

    def start(self):
        return self

    def read(self):
        return None, 0.0, 0

    def stop(self):
        pass

    def describe(self):
        return self.title

    @property
    def age(self):
        return 0.0
