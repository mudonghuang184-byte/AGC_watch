# -*- coding: utf-8 -*-
"""外部推流来源：给"以后接微信机器人 / 解码器 / 其他系统"预留的入口。

用法（对方拿到一帧就推一帧，推什么算什么）：

    from agc_watch.source.external import push_frame, push_jpeg
    push_frame(bgr_ndarray)          # 已有 OpenCV 图
    push_jpeg(jpeg_bytes)            # 微信机器人/HTTP 接口收到的图片字节

判据侧照常按采样周期取最新一帧，不会因为对方推得快而堆积
（LatestFrame 只保留最新一帧）。

⚠ 须知：外部推流是"别人给什么就看什么"，无法判断画面是否真的在刷新。
若对方在卡死时仍持续推同一张旧图，冻结判据依然能识别（帧差为 0），
但如果对方干脆停止推送，则表现为"断流"，会被单独报成设备异常。
"""

import cv2
import numpy as np

from .base import FrameSource, LatestFrame


class ExternalSource(FrameSource):
    kind = 'external'
    title = '外部推流'

    def __init__(self):
        self.latest = LatestFrame()
        self._count = 0
        self._w = 0
        self._h = 0

    def start(self):
        # 工厂复用单例，上一轮缓存不能充当本轮首帧。
        self.latest.put(None, 0.0)
        self._count = 0
        return self

    def push(self, frame_bgr, ts=None):
        if frame_bgr is None:
            return
        self._count += 1
        self._h, self._w = frame_bgr.shape[:2]
        self.latest.put(frame_bgr, ts)

    def read(self):
        return self.latest.get()

    def describe(self):
        if not self._count:
            return '外部推流（等待数据）'
        return '外部推流 %dx%d，已收 %d 帧' % (self._w, self._h, self._count)

    @property
    def age(self):
        return self.latest.age()


EXTERNAL = ExternalSource()


def push_frame(frame_bgr, ts=None):
    """供外部模块调用：推入一帧 BGR 图。"""
    EXTERNAL.push(frame_bgr, ts)


def push_jpeg(data, ts=None):
    """供外部模块调用：推入一张 JPEG/PNG 的字节串（微信机器人常给这种）。"""
    if not data:
        return False
    arr = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return False
    EXTERNAL.push(img, ts)
    return True
