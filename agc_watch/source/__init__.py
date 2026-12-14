# -*- coding: utf-8 -*-
"""采集来源工厂。

新增一种来源只需两步：
1. 在这个包里写一个 FrameSource 子类，实现 start / read / stop / describe；
2. 在 create_source 里加一个分支。

判据层、界面层都不需要改。
"""

from .base import FrameSource, LatestFrame
from .external import EXTERNAL, ExternalSource, push_frame, push_jpeg
from .screen import ScreenSource
from .stream import StreamSource
from .usb import CaptureSource, UsbCamera

SOURCE_TYPES = (
    ('usb', 'USB 摄像头'),
    ('screen', '桌面画面'),
    ('replay', '视频文件'),
    ('stream', '网络流 RTSP'),
    ('external', '外部推流'),
)


def create_source(cfg, source_cfg=None):
    """按配置创建来源实例（不启动）。

    注意：screen 来源必须在主线程创建并 start()，因为内部用 QTimer 抓屏。
    replay 是生成器接口（frames()），由 worker 单独处理，这里不返回它。
    """
    s = dict(source_cfg or cfg.get('source') or {})
    kind = s.get('type') or 'usb'

    if kind == 'usb':
        u = s.get('usb') or {}
        return UsbCamera(index=int(u.get('index', 0)),
                         width=int(u.get('width', 1920)),
                         height=int(u.get('height', 1080)),
                         fps=int(u.get('fps', 10)))
    if kind == 'screen':
        sc = s.get('screen') or {}
        return ScreenSource(index=int(sc.get('index', 0)),
                            interval=float(sc.get('interval', 0.2)),
                            mode=sc.get('mode', 'full'),
                            rect=sc.get('rect'),
                            regions=sc.get('regions'),
                            hwnd=int(sc.get('hwnd', 0) or 0),
                            pid=int(sc.get('pid', 0) or 0),
                            title=sc.get('title', ''))
    if kind == 'stream':
        st = s.get('stream') or {}
        url = (st.get('url') or '').strip()
        if not url:
            raise ValueError('网络流地址为空，请在"设置 - 采集来源"里填写')
        return StreamSource(url)
    if kind == 'external':
        return EXTERNAL
    raise ValueError('未知来源类型：%s' % kind)
