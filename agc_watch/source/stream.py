# -*- coding: utf-8 -*-
"""网络流采集（RTSP / HTTP / RTMP）。

相机、NVR、解码器输出的 RTSP 流直接填 URL 即可。
强制走 TCP：UDP 丢包会产生花屏帧，花屏会被帧差判据当成"画面在变"，导致漏报。
"""

from .usb import CaptureSource


class StreamSource(CaptureSource):
    kind = 'stream'
    title = '网络流'

    def __init__(self, url):
        super(StreamSource, self).__init__(url, mjpg=False)
