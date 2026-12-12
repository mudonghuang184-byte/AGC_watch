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
from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage

from ..runner import Monitor
from ..source.replay import ReplaySource


def to_qimage(frame_bgr):
    rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
    h, w, ch = rgb.shape
    return QImage(rgb.data, w, h, ch * w, QImage.Format_RGB888).copy()


class MonitorWorker(QThread):
    frame_ready = Signal(QImage)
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
        self._running = False
        self._lock = threading.Lock()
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

    # ------------------------------------------------------------------
    def update_config(self, cfg):
        with self._lock:
            self._cfg = copy.deepcopy(cfg)
            self._rebuild = True

    def stop(self):
        self._running = False

    # ------------------------------------------------------------------
    # 回放控制接口（界面线程调用）
    # ------------------------------------------------------------------
    def replay_seek(self, seconds):
        """请求跳到指定秒。真正生效在回放循环下一次迭代。"""
        with self._lock:
            self._rp_seek = max(0.0, float(seconds))
            self._rp_paused = False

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

    def _snapshot(self, frame, tag, cfg):
        if not (cfg.get('store') or {}).get('save_snapshot', True):
            return ''
        d = (cfg.get('store') or {}).get('dir') or self._events_dir
        if not os.path.isabs(d):
            d = os.path.join(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))), d)
        if not os.path.isdir(d):
            os.makedirs(d)
        safe = ''.join(ch for ch in (tag or 'event') if ch not in '\\/:*?"<>|')
        name = time.strftime('%Y%m%d_%H%M%S') + '_' + safe + '.jpg'
        path = os.path.join(d, name)
        try:
            ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
            if ok:
                buf.tofile(path)
                return path
        except Exception:
            pass
        return ''

    def _device_event(self, text, level='警告'):
        self.event_ready.emit({'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                               'level': level, 'kind': 'device', 'task': '采集',
                               'task_id': '', 'text': text, 'shot': ''})

    # ------------------------------------------------------------------
    def _judge(self, monitor, frame, now, cfg):
        res = monitor.step(frame, now)
        for tid, v in res['tasks'].items():
            self._hist.setdefault(tid, deque(maxlen=180)).append(v.get('ratio', 0.0))
        self.tasks_ready.emit({
            't': now,
            'tasks': res['tasks'],
            'history': dict((k, list(v)) for k, v in self._hist.items()),
        })
        for ev in res['events']:
            # 只给"首次报警"和"警告"存图：恢复事件与重复提醒再存一张会迅速堆满磁盘，
            # 而且翻图时全是同一幅画面，反而把真正的异常淹掉。
            need = (ev.get('level') in ('严重', '警告') and not ev.get('repeat')
                    and ev.get('kind') != 'device')
            ev['shot'] = (self._snapshot(frame, ev.get('task') or ev.get('task_id')
                                         or 'event', cfg) if need else '')
            self.event_ready.emit(ev)
        return res

    # ------------------------------------------------------------------
    def run(self):
        self._running = True
        try:
            if self._replay:
                self._run_replay()
            else:
                self._run_live()
        except Exception as exc:            # 线程内异常必须上报，否则界面只会"静止"
            self.failed.emit('采集线程异常：%s' % exc)

    def _run_replay(self):
        path = self._replay.get('path')
        with self._lock:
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
        T_s = float(cfg['timing']['T_s'])

        # 判据按虚拟时刻 t 判定，与视频真实帧号无关：进度条拖到哪，
        # 判定就从那一刻重新起算，不会把"跳过的空白"算成静默时长。
        play_t = 0.0          # 下一帧的虚拟时刻
        n = 0
        last_emit = 0.0

        while self._running:
            with self._lock:
                seek = self._rp_seek
                self._rp_seek = None
                paused = self._rp_paused
                speed = max(0.1, self._rp_speed)

            # 1) 处理跳转：定位到该秒，重新起算判据状态
            if seek is not None:
                target = max(0.0, min(seek, max(0.0, dur - 1e-3)))
                if not src.seek(target):
                    self.event_ready.emit({
                        'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                        'level': '信息', 'kind': 'info', 'task': '回放',
                        'task_id': '', 'text': '该位置无法定位，已回到起点', 'shot': ''})
                    target = 0.0
                    src.seek(target)
                play_t = target
                monitor = Monitor(cfg)          # 跳转即重置判据，避免跨段误判
                n = 0
                frame, _ = src.read_at(play_t)
                if frame is not None:
                    self.frame_ready.emit(to_qimage(frame))
                # 关键：跳转后立刻更新"当前播放位置"。否则界面拖到 60s、
                # 紧接着一暂停，界面会拿旧的 0.0 把进度条弹回开头。
                with self._lock:
                    self._rp_pos = play_t
                self.replay_state.emit({'t': play_t, 'dur': dur,
                                        'playing': not paused, 'speed': speed})
                # 定到目标帧后，下一轮从下一帧继续
                src.seek(play_t)

            # 2) 暂停：只发一次状态，别空转吃 CPU
            if paused:
                with self._lock:
                    pos = self._rp_pos
                self.replay_state.emit({'t': pos, 'dur': dur,
                                        'playing': False, 'speed': speed})
                self.msleep(80)
                continue

            # 3) 顺序推进：每次读一帧，按倍速节流
            frame, frame_t = src.read_next()
            if frame is None:
                break
            with self._lock:
                self._rp_pos = frame_t

            cfg, rebuild = self._current_cfg()
            if rebuild:
                monitor = Monitor(cfg)
                T_s = float(cfg['timing']['T_s'])

            # 预览刷新率限制在 ~12fps，避免把 UI 线程的信号队列灌满
            now = time.time()
            if now - last_emit >= 0.08:
                last_emit = now
                self.frame_ready.emit(to_qimage(frame))
                self.replay_state.emit({'t': frame_t, 'dur': dur,
                                        'playing': True, 'speed': speed})

            # 判据节拍：虚拟时钟每跨过 T_s 采样一次
            if play_t <= frame_t + 1e-9:
                self._judge(monitor, frame, frame_t, cfg)
                n += 1
                play_t = frame_t + T_s

            # 按倍速节流：speed=1 为原速，speed=4 为 4 倍速
            step_ms = (1.0 / max(1e-6, src.fps)) * 1000.0 / speed
            if step_ms > 1:
                self.msleep(int(min(step_ms, 200)))

            if dur > 0 and frame_t >= dur - 1e-3:
                break

        # 收尾：把最终位置报给界面，并提示回放结束
        with self._lock:
            pos = self._rp_pos
        self.replay_state.emit({'t': pos, 'dur': dur, 'playing': False, 'speed': speed})
        self.event_ready.emit({'time': time.strftime('%H:%M:%S'), 'ts': time.time(),
                               'level': '信息', 'kind': 'info', 'task': '回放',
                               'task_id': '', 'text': '回放结束，共 %d 个采样点' % n,
                               'shot': ''})


    def _run_live(self):
        if self._source is None:
            self.failed.emit('没有可用的采集来源')
            return
        cfg, _ = self._current_cfg()
        monitor = Monitor(cfg)
        T_s = float(cfg['timing']['T_s'])
        last_sample = 0.0
        last_preview = 0.0
        frames = 0
        t0 = time.time()
        offline = False

        while self._running:
            now = time.time()
            cfg, rebuild = self._current_cfg()
            if rebuild:
                monitor = Monitor(cfg)
                T_s = float(cfg['timing']['T_s'])

            frame, ts, _ = self._source.read()
            if frame is None:
                if not offline:
                    offline = True
                    self._device_event('尚未取到画面，正在等待来源（%s）'
                                       % self._source.describe())
                self.msleep(200)
                continue

            age = max(0.0, now - ts) if ts else 0.0
            if age > 3 * T_s:
                if not offline:
                    offline = True
                    self._device_event('画面连续 %.0f 秒未更新，判定断流，正在重连' % age)
            elif offline:
                offline = False
                self._device_event('画面已恢复', level='恢复')

            if now - last_preview >= 0.1:
                last_preview = now
                self.frame_ready.emit(to_qimage(frame))
                frames += 1
                self.health.emit({'w': frame.shape[1], 'h': frame.shape[0],
                                  'fps': frames / max(0.1, now - t0),
                                  'age': age, 'source': self._source.describe()})

            if now - last_sample >= T_s:
                last_sample = now
                self._judge(monitor, frame, now, cfg)

            self.msleep(20)
