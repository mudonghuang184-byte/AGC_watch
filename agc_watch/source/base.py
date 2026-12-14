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


class FrameFreshness:
    """只接收本轮来源递增的新帧。重复读缓存不能刷新到达时钟。"""

    def __init__(self):
        self.seq = -1
        self.arrival = None
        self.age = 0.0

    def check(self, frame, ts, seq, now, limit):
        tick = time.monotonic()
        gap = self.arrival is not None and tick - self.arrival >= limit
        if frame is None or seq < self.seq:
            return 'offline'
        if seq == self.seq:
            if self.arrival is not None:
                self.age = tick - self.arrival
            return 'offline' if gap or self.arrival is None else 'duplicate'
        self.seq = seq
        self.age = now - ts
        if not (ts > 0 and 0 <= self.age < limit):
            self.arrival = None
            return 'offline'
        self.arrival = tick - self.age
        return 'gap' if gap else 'fresh'


class LatestFrame(object):
    """容量为 1 的帧缓存，新帧直接覆盖旧帧。

    必须这样做的原因：若"读一帧算一帧"，一旦判据耗时波动，采集端缓冲会持续
    堆积，跑几小时后画面延迟可达数十秒——这类应用最常见的隐性故障。
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None
        self._captured = None
        self._seq = 0

    def put(self, frame, ts=None):
        captured = time.monotonic()
        if ts is not None:
            # 外部帧的时间戳是墙钟；只在接收时换算一次，保留其已有延迟。
            ts, wall = float(ts), time.time()
            captured = captured - (wall - ts) if 0 < ts <= wall else None
        with self._lock:
            self._frame = frame
            self._captured = captured
            self._seq += 1

    def get(self):
        """返回 (frame, ts, seq)。frame 是副本，可安全在别的线程处理。"""
        with self._lock:
            if self._frame is None:
                return None, 0.0, self._seq
            frame = self._frame.copy()
            # 接口仍返回墙钟秒。校时后依照单调帧龄映射，不能把陈帧变成新帧。
            ts = (time.time() - (time.monotonic() - self._captured)
                  if self._captured is not None else 0.0)
            return frame, ts, self._seq

    def age(self):
        with self._lock:
            if self._captured is None:
                return 0.0
            return max(0.0, time.monotonic() - self._captured)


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
