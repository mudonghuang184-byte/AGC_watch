# -*- coding: utf-8 -*-
"""未开始监测时先抓一帧画面，让用户"先看到画面，再框选任务"。

为什么需要它
------------
以前画面只由判据线程推送，也就是**必须先点「开始监测」才有画面**。可是框选任务
这件事本身就发生在"还没开始"的时候：人得看着画面才能拖出要监测的那一块。于是
现场流程被绕成"想框选 → 提示先开始监测 → 开始 → 框选 → 再停"，USB 摄像头、
视频文件、网络流三种模式全都卡在这一步，表现就是"点框选新任务一直打不开"。

做法
----
按当前配置**临时**打开一次来源，取到第一帧就立刻释放：

  · usb / stream：create_source 后 start()，轮询 read() 直到有帧；
  · replay：直接打开文件读第一帧（比走一轮采集线程快得多）；
  · screen：仅手动框选指定窗口时读取一帧，不启动桌面定时器；
  · external：不预取，外部推流没有主动拉取的口子。

两个细节值得写下来：

1. **连读几帧再交出去**。摄像头刚打开的头一两帧是黑的（自动曝光/白平衡还没收敛），
   拿它当"画布"去框选，框出来的位置和真正采集时的画面会对不上。
2. **拿到就停**。Windows 上摄像头是独占的，多留一秒，用户紧接着点「开始监测」
   就可能吃到"打不开设备"。所以取完立刻 stop()，并且开始监测前会等这边退干净。
"""

import threading
import time
from copy import deepcopy

from PySide6.QtCore import QObject, Signal

from ..source import create_source
from ..source.replay import ReplaySource

# 连读几帧算"画面已经稳定"（自动曝光要几帧才收敛）
STABLE_FRAMES = 3
# 等第一帧的上限。网络流握手慢，给到 8 秒；超时按失败处理，不把界面吊住。
MAX_WAIT_S = 8.0
# 两次取帧的最小间隔，别把 CPU 打满
POLL_S = 0.06


def supports(cfg):
    """这一套采集方式能不能/需不需要预取。"""
    kind = ((cfg or {}).get('source') or {}).get('type') or 'usb'
    return kind in ('usb', 'stream', 'replay')


class FramePrefetch(QObject):
    """后台抓一帧，回来在主线程发 grabbed(帧, 失败原因)。"""

    grabbed = Signal(int, object, str)     # 请求编号、帧、失败原因

    def __init__(self, parent=None):
        super(FramePrefetch, self).__init__(parent)
        self._busy = False
        self.generation = 0
        self._cancel = threading.Event()
        self._thread = None
        self._pending = None

    @property
    def busy(self):
        return self._busy

    @property
    def waiting(self):
        return self._busy and not self._cancel.is_set()

    def cancel(self):
        """放弃本次预取（用户已经点了开始监测）。"""
        self.generation += 1
        self._cancel.set()

    def wait_idle(self, timeout=2.0):
        """等线程退干净。开始监测前必须调：摄像头是独占的。"""
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout)
            if t.is_alive():
                return False
        # 预取线程可能已经退出，但设备还卡在底层 read()。
        if self._pending is not None:
            if self._pending.stop(timeout=0) is False:
                return False
            self._pending = None
        return True

    # ------------------------------------------------------------------
    def grab(self, cfg):
        """发起一次预取。已在取或这套来源不支持预取时返回 False。"""
        src = cfg['source']
        window = src.get('type') == 'screen' and src['screen']['mode'] == 'window'
        if self._busy or not (supports(cfg) or window) or not self.wait_idle(0):
            return False
        src_cfg = deepcopy((cfg or {}).get('source') or {})
        self._busy = True
        self._cancel.clear()
        self.generation += 1
        self._thread = threading.Thread(target=self._run, args=(src_cfg, self.generation),
                                        name='prefetch')
        self._thread.daemon = True
        self._thread.start()
        return True

    # ------------------------------------------------------------------
    def _run(self, src_cfg, generation):
        frame, err = None, ''
        kind = src_cfg.get('type') or 'usb'
        try:
            if kind == 'replay':
                frame, err = self._from_file(src_cfg)
            elif kind == 'screen':
                src = create_source({'source': src_cfg})
                frame = src._grab_window()
                err = src.note
            else:
                frame, err = self._from_capture(src_cfg, kind)
        except TimeoutError:
            err = '预取设备尚未停止，请稍后再试'
        except Exception:
            err = '预取画面失败，请检查采集来源和设备占用'
        finally:
            self._busy = False
        self.grabbed.emit(generation, frame, err)

    def _from_file(self, src_cfg):
        path = ((src_cfg.get('replay') or {}).get('path') or '').strip()
        if not path:
            return None, '还没有选择视频文件'
        rp = None
        try:
            rp = ReplaySource(path)
            # 第一帧常常是黑场/片头，退到 1 秒处取，更接近"要框的那一帧"
            frame, _t = rp.read_at(1.0 if rp.duration > 1.5 else 0.0)
            if frame is None:
                frame, _t = rp.read_at(0.0)
            if frame is None:
                return None, '视频文件读不出画面，请检查格式和读取权限'
            return frame, ''
        finally:
            if rp is not None:
                rp.close()

    def _from_capture(self, src_cfg, kind):
        src = create_source({'source': src_cfg})
        self._pending = src
        frame = None
        good = 0
        try:
            src.start()
            deadline = time.monotonic() + MAX_WAIT_S
            while time.monotonic() < deadline and not self._cancel.is_set():
                f, _ts, _seq = src.read()
                if f is not None:
                    frame = f
                    good += 1
                    if good >= STABLE_FRAMES:
                        break
                self._cancel.wait(POLL_S)
        finally:
            if src.stop() is False:
                raise TimeoutError('采集设备尚未停止')
            self._pending = None
        if self._cancel.is_set():
            return None, ''
        if frame is None:
            what = '摄像头' if kind == 'usb' else '网络流'
            return None, '%s没有画面：检查设备/地址是否可用' % what
        return frame, ''
