# -*- coding: utf-8 -*-
"""采集 + 判据工作线程。

界面线程只做绘制；取帧、判据、存图都在这里，避免 1080p 图像转换卡住 UI。
两种模式共用同一套判据流程：
    live    来源对象（摄像头 / 桌面画面 / 网络流 / 外部推流），判据每 T_s 秒一次
    replay  视频文件，按倍速推进虚拟时钟，便于办公室复现故障
"""

import copy
import os
import threading
import time
from collections import deque

import cv2
from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QImage

from ..config import KIND_FREEZE, _valid_rect
from ..evidence import EvidenceError, save_snapshot
from ..runner import Monitor
from ..source.base import FrameFreshness
from ..source.replay import ReplaySource
from ..vision import pairshot
from ..vision import roi as roi_mod

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def to_qimage(frame_bgr):
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    return QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888).copy()


class MonitorWorker(QThread):
    frame_ready = Signal(QImage)
    preview_ready = Signal()
    tasks_ready = Signal(dict)
    event_ready = Signal(dict)
    health = Signal(dict)
    failed = Signal(str)
    # 回放进度：{'t': 当前秒, 'dur': 总时长, 'playing': 是否在跑, 'speed': 倍速}
    replay_state = Signal(dict)

    def __init__(self, cfg, source=None, replay=None, events_dir='events', parent=None):
        super(MonitorWorker, self).__init__(parent)
        self._cfg = copy.deepcopy(cfg)
        self._source = source
        self._replay = dict(replay) if replay else None
        self._events_dir = events_dir
        self._running = True
        self._lock = threading.Lock()
        # 原图和伴随状态在生产线程内覆盖，排入 GUI 的只有一个无参数唤醒。
        self._preview = {}
        self._preview_epoch = 0
        self._queued_epoch = None
        self.frame_ready.connect(self._preview_frame, Qt.DirectConnection)
        self.health.connect(self._preview_health, Qt.DirectConnection)
        self.replay_state.connect(self._preview_replay, Qt.DirectConnection)
        self._rebuild = True
        self._hist = {}
        self._device_reported = False
        # 回放控制：由界面线程写、回放线程读，统一用 _lock 保护
        self._rp_paused = False
        self._rp_speed = float((replay or {}).get('speed', 1.0) or 1.0)
        self._rp_seek = None          # 待跳转的秒数；None 表示没有请求
        self._rp_pos = 0.0            # 当前虚拟播放位置（秒）
        self._rp_dur = 0.0
        self._rp_src = None
        # 任务的采样周期可能不同；各自只留一张原始大小的 ROI 和采样墙钟。
        self._prev_rois = {}

    # ------------------------------------------------------------------
    def update_config(self, cfg):
        with self._lock:
            self._cfg = copy.deepcopy(cfg)
            self._rebuild = True

    def stop(self):
        with self._lock:
            self._running = False
            self._preview.clear()

    def _preview_frame(self, image):
        self._queue_preview('frame', image)

    def _preview_health(self, health):
        self._queue_preview('health', health)

    def _preview_replay(self, state):
        self._queue_preview('replay', state)

    def _queue_preview(self, key, value):
        with self._lock:
            if not self._running or self._rp_seek is not None:
                return
            self._preview[key] = value
            if self._queued_epoch is not None:
                return
            self._queued_epoch = self._preview_epoch
        self.preview_ready.emit()

    def take_preview(self):
        with self._lock:
            if not self._preview or self._queued_epoch == self._preview_epoch:
                data, self._preview = self._preview, {}
                self._queued_epoch = None
                return data
            # 断流前的唤醒排在离线清屏之前；复连图必须等清屏和恢复事件先处理完。
            self._queued_epoch = self._preview_epoch
        self.preview_ready.emit()
        return {}

    # ------------------------------------------------------------------
    # 回放控制接口（界面线程调用）
    # ------------------------------------------------------------------
    def replay_seek(self, seconds):
        """请求跳到指定秒。真正生效在回放循环下一次迭代。"""
        with self._lock:
            self._rp_seek = max(0.0, float(seconds))
            self._rp_paused = False
            self._preview.clear()

    def replay_pause(self, on=True):
        with self._lock:
            self._rp_paused = bool(on)

    def replay_resume(self):
        with self._lock:
            self._rp_paused = False

    def replay_set_speed(self, speed):
        with self._lock:
            self._rp_speed = max(0.1, float(speed))

    def replay_position(self):
        with self._lock:
            return self._rp_pos, self._rp_dur, self._rp_paused


    # ------------------------------------------------------------------
    def _current_cfg(self):
        """取当前配置。

        以前无论有没有人改配置都 deepcopy 一份，回放时每帧 1.15 ms——30fps 下
        就是一成的帧时间花在复制自己没变的东西上。现在只在"配置真的变了"
        （_rebuild 置位）时才复制；否则直接把只读引用给出去。
        调用方（Monitor、_snapshot）都只读，不会改这份配置。
        """
        with self._lock:
            rebuild = self._rebuild
            self._rebuild = False
            if not rebuild:
                return self._cfg, False
            return copy.deepcopy(self._cfg), True

    def _reconfigure(self, monitor, cfg):
        for tid in monitor.reconfigure(cfg):
            self._hist.pop(tid, None)
            self._prev_rois.pop(tid, None)

    def _save_img(self, img, tag, cfg):
        """把一张已经处理好的图存成 jpg（对比图走这里，不再二次裁剪）。"""
        if img is None or getattr(img, 'size', 0) == 0:
            raise ValueError('报警截图区域为空')
        store = cfg.get('store') or {}
        return save_snapshot(img, store.get('dir', self._events_dir), tag, quality=88,
                             root=ROOT, log_dir=store.get('log_dir', 'logs'))

    def _device_event(self, text, level='警告'):
        if level == '警告':
            self._prev_rois.clear()
            with self._lock:
                self._preview.clear()
                self._preview_epoch += 1
        self.event_ready.emit({'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                               'level': level, 'kind': 'device', 'task': '采集',
                               'task_id': '', 'text': text, 'shot': ''})

    # ------------------------------------------------------------------
    def _task_of(self, cfg, ev):
        tid = ev.get('task_id') or ''
        for t in (cfg.get('tasks') or []):
            if t.get('id') == tid:
                return t
        return None

    def _freeze_pair(self, frame, rect, ev, cur_time):
        """卡死报警：把"上一次采样 / 本次采样"按同一块 ROI 拼成对比图。

        为什么不用单张：卡死这件事的结论就是"这两次之间没变"，
        单张静止画面证明不了任何东西；并排摆出来，值班一眼就能核对
        （也能立刻发现是不是框错了区域、画面是不是被挡了）。

        两个角标必须是"相邻两次采样"的时刻（上拍 / 本拍），同一时钟基准。
        不能用 ev['time']：卡死首报时它被回溯成 trigger_t=最后变化+D，
        而报警恰在最后变化+D 之后第一拍被发现，两者总落在同一秒——
        这正是"上次采样和本次采样时间显示一样"的根因。报警成立时刻
        由日志的 ev['time'] 单独承载，不占对比图的采样角标。
        """
        cur = roi_mod.crop(frame, rect)
        prev, prev_time = self._prev_rois.get(ev['task_id'], (None, ''))
        if prev is not None and prev.shape != cur.shape:
            prev, prev_time = None, ''
        return pairshot.make_pair(prev, cur,
                                  prev_time=prev_time, cur_time=cur_time,
                                  ratio=ev.get('ratio'))

    def _remember_freeze_samples(self, frame, res, stamp):
        for tid in res['sampled']:
            verdict = res['tasks'][tid]
            if KIND_FREEZE not in verdict['checks']:
                continue
            self._prev_rois.pop(tid, None)
            try:
                roi = roi_mod.crop(frame, verdict['rect'])
                if roi.size:
                    self._prev_rois[tid] = roi.copy(), stamp
            except Exception as exc:
                self.failed.emit('无法保留卡死对比图（%s），请检查任务区域和可用内存'
                                 % type(exc).__name__)

    def _judge(self, monitor, frame, now, cfg, wall=None):
        saving = (cfg.get('store') or {}).get('save_snapshot', True)
        if not saving:
            self._prev_rois.clear()
        res = monitor.offer(frame, now, wall=wall)
        if res is None:
            return None
        # 本拍采样时刻（墙钟）：对比图的"本次采样"角标与下次的"上次采样"同源，
        # 这样两侧只差一个采样周期，不会因回溯 trigger_t 而撞成同一秒。
        stamp = time.strftime('%H:%M:%S', time.localtime(wall))
        for tid in res['sampled']:
            v = res['tasks'][tid]
            self._hist.setdefault(tid, deque(maxlen=180)).append(v.get('ratio', 0.0))
        self.tasks_ready.emit({
            't': now if wall is None else wall,
            'tasks': res['tasks'],
            'history': dict((k, list(v)) for k, v in self._hist.items()),
        })
        for ev in res['events']:
            if self._replay:
                # 文件偏移不是 Unix 时间；记录演练发生的墙钟时刻并保留媒体秒。
                ev.update(source='replay', media_t='%.3f' % ev['ts'],
                          ts=time.time(), time=stamp)
            # 只给"首次报警"和"警告"存图：恢复事件与重复提醒再存一张会迅速堆满磁盘，
            # 而且翻图时全是同一幅画面，反而把真正的异常淹掉。
            need = (ev.get('level') in ('严重', '警告') and not ev.get('repeat')
                    and ev.get('kind') != 'device')
            if not need or not saving:
                ev['shot'] = ''
                self.event_ready.emit(ev)
                continue
            # 裁剪或保存失败时仍交付告警，绝不改存整帧。
            try:
                task = self._task_of(cfg, ev)
                rect = task.get('rect') if task else None
                if not _valid_rect(rect):
                    raise ValueError('任务区域无效')
                if ev.get('kind') == KIND_FREEZE:
                    img = self._freeze_pair(frame, rect, ev, stamp)
                else:
                    img = roi_mod.crop(frame, rect)
                ev['shot'] = self._save_img(img, task['id'], cfg)
            except EvidenceError as exc:
                ev['shot'] = ''
                self.failed.emit('未保存报警截图：%s' % exc)
            except Exception as exc:
                ev['shot'] = ''
                self.failed.emit('未保存报警截图（%s），请检查任务区域、目录权限和磁盘空间'
                                 % type(exc).__name__)
            self.event_ready.emit(ev)
        if saving:
            self._remember_freeze_samples(frame, res, stamp)
        return res

    # ------------------------------------------------------------------
    def run(self):
        try:
            if self._replay:
                self._run_replay()
            else:
                self._run_live()
        except Exception as exc:            # 线程内异常必须上报，否则界面只会"静止"
            self.failed.emit('采集线程异常：%s' % exc)
        finally:
            self._prev_rois.clear()
            if self._rp_src is not None:
                self._rp_src.close()
                self._rp_src = None

    def _run_replay(self):
        path = self._replay.get('path')
        with self._lock:
            if not self._running:
                return
            speed = self._rp_speed
        try:
            src = ReplaySource(path)
        except Exception as exc:
            self.failed.emit('无法打开视频文件：%s' % exc)
            return
        self._rp_src = src
        dur = src.duration
        with self._lock:
            self._rp_dur = dur
            self._rp_pos = 0.0

        cfg, _ = self._current_cfg()
        monitor = Monitor(cfg)
        # 判据按虚拟时刻 t 判定，与视频真实帧号无关：进度条拖到哪，
        # 判定就从那一刻重新起算，不会把"跳过的空白"算成静默时长。
        play_t = 0.0          # 下一帧的虚拟时刻
        n = 0
        last_emit = -1.0
        last_pause = None
        unshown = None

        while self._running:
            with self._lock:
                seek = self._rp_seek
                self._rp_seek = None
                paused = self._rp_paused
                speed = max(0.1, self._rp_speed)

            # 1) 处理跳转：定位到该秒，重新起算判据状态
            if seek is not None:
                unshown = None
                self._hist.clear()
                self._prev_rois.clear()
                target = max(0.0, min(seek, max(0.0, dur - 1e-3)))
                if not src.seek(target):
                    self.event_ready.emit({
                        'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                        'level': '信息', 'kind': 'info', 'task': '回放',
                        'source': 'replay', 'task_id': '', 'text': '该位置无法定位，已回到起点', 'shot': ''})
                    target = 0.0
                    src.seek(target)
                play_t = target
                monitor = Monitor(cfg)          # 跳转即重置判据，避免跨段误判
                n = 0
                frame, _ = src.read_at(play_t)
                if frame is not None:
                    self.frame_ready.emit(to_qimage(frame))
                    last_emit = time.monotonic()
                # 关键：跳转后立刻更新"当前播放位置"。否则界面拖到 60s、
                # 紧接着一暂停，界面会拿旧的 0.0 把进度条弹回开头。
                with self._lock:
                    self._rp_pos = play_t
                if not paused:
                    self.replay_state.emit({'t': play_t, 'dur': dur,
                                            'playing': True, 'speed': speed})
                # 定到目标帧后，下一轮从下一帧继续
                src.seek(play_t)

            # 2) 暂停：只发一次状态，别空转吃 CPU
            if paused:
                with self._lock:
                    pos = self._rp_pos
                if unshown is not None:
                    self.frame_ready.emit(to_qimage(unshown))
                    unshown = None
                if last_pause != (pos, speed):
                    last_pause = (pos, speed)
                    self.replay_state.emit({'t': pos, 'dur': dur,
                                            'playing': False, 'speed': speed})
                self.msleep(80)
                continue
            last_pause = None

            # 3) 顺序推进：每次读一帧，按倍速节流
            frame, frame_t = src.read_next()
            if not self._running or frame is None:
                break
            with self._lock:
                self._rp_pos = frame_t

            cfg, rebuild = self._current_cfg()
            if rebuild:
                self._reconfigure(monitor, cfg)

            # 只限制预览转换频率；暂停或结束时补上最后一张未展示的原帧。
            now = time.monotonic()
            if now - last_emit >= 0.08:
                last_emit = now
                unshown = None
                self.frame_ready.emit(to_qimage(frame))
                self.replay_state.emit({'t': frame_t, 'dur': dur,
                                        'playing': True, 'speed': speed})
            else:
                unshown = frame

            # 每张解码帧入栈，按任务各自的到期点判定。
            if self._judge(monitor, frame, frame_t, cfg) is not None:
                n += 1

            # 按倍速节流：speed=1 为原速，speed=4 为 4 倍速
            step_ms = (1.0 / max(1e-6, src.fps)) * 1000.0 / speed
            if step_ms > 1:
                self.msleep(int(min(step_ms, 200)))

            if dur > 0 and frame_t >= dur - 1e-3:
                break

        # 收尾：把最终位置报给界面，并提示回放结束
        with self._lock:
            pos = self._rp_pos
        if unshown is not None and self._running:
            self.frame_ready.emit(to_qimage(unshown))
        if last_pause != (pos, speed):
            self.replay_state.emit({'t': pos, 'dur': dur, 'playing': False, 'speed': speed})
        self.event_ready.emit({'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                               'level': '信息', 'kind': 'info', 'task': '回放',
                               'source': 'replay', 'task_id': '', 'text': '回放结束，共 %d 个采样点' % n,
                               'shot': ''})


    def _run_live(self):
        if self._source is None:
            self.failed.emit('没有可用的采集来源')
            return
        cfg, _ = self._current_cfg()
        monitor = Monitor(cfg)
        # 最快任务的周期仅用来计算断流阈值。
        T_s = monitor.tick()
        last_preview = -1.0
        frames = 0
        t0 = time.monotonic()
        offline = ''
        freshness = FrameFreshness()

        while self._running:
            cfg, rebuild = self._current_cfg()
            if rebuild:
                self._reconfigure(monitor, cfg)
                T_s = monitor.tick()

            frame, ts, seq = self._source.read()
            if not self._running:
                break
            now, wall = time.monotonic(), time.time()
            state = freshness.check(frame, ts, seq, wall, 3 * T_s)
            if state == 'offline':
                reason = getattr(self._source, 'note', '') or '未收到新鲜画面，请检查采集来源'
                if offline != reason:
                    offline = reason
                    self._device_event('已暂停判定：' + reason)
                self.msleep(200)
                continue
            if state == 'duplicate':
                self.msleep(20)
                continue
            if offline or state == 'gap':
                # 缺帧期间没有判据证据：不能计为静止，也不能跨断流拼对比图。
                monitor.reset_evidence()
                self._hist.clear()
                self._prev_rois.clear()
                last_preview = -1.0
                frames, t0 = 0, now
                if offline:
                    self._device_event('已收到新画面，重新采样', level='恢复')
                    offline = ''
                else:
                    self._device_event('采样间隔过长，已重新建立画面基线', level='信息')

            if now - last_preview >= 0.1:
                last_preview = now
                self.frame_ready.emit(to_qimage(frame))
                frames += 1
                self.health.emit({'w': frame.shape[1], 'h': frame.shape[0],
                                  'fps': frames / max(0.1, now - t0),
                                  'age': freshness.age, 'source': self._source.describe()})

            self._judge(monitor, frame, now, cfg, wall)

            self.msleep(20)
