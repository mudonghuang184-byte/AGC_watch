# -*- coding: utf-8 -*-
"""监测编排：一帧画面 -> 每个区域 -> 区域内勾选的若干判据 -> 各自告警。

V3 的关键变化：一个区域可以同时勾选多种判据。
同一块 ROI 会被复用给多个判据（只裁剪一次），每条判据各有自己的状态机、
去抖和冷却时间，互不干扰：

    时钟区域：☑ 卡死 + ☑ 文字　—— 既怕画面冻住，也想抓告警条文字
    压板区域：☑ 状态　　　　　 —— 只认颜色三态
    告警条　：☑ 文字　　　　　 —— 只认关键字

告警冷却按"任务 + 判据"分别计算：文字报警不该压掉同一区域的卡死报警。
"""

import time

import cv2

from .config import (CHECK_ORDER, KIND_FREEZE, KIND_SHORT, KIND_STATE,
                     KIND_TEXT, KIND_NAMES)
from .vision import roi as roi_mod
from .vision.freeze import ST_BLOCKED, FreezeJudge
from .vision.tstack import FrameStack
from .vision.state import (MODE_APPEAR, MODE_REF, ST_ABSENT, ST_DIFF, ST_IN,
                           ST_MATCH, ST_OUT, ST_UNKNOWN, StateJudge)
from .vision.text import ST_ABSENT, ST_FOUND, ST_IDLE, TextJudge
from .vision.textsnap import TextSnapshot

LEVEL_SERIOUS = '严重'
LEVEL_WARN = '警告'
LEVEL_INFO = '信息'
LEVEL_RECOVER = '恢复'

# 有"静默时长"语义的判据：只有卡死（画面一动不动）。
# 汇总行用它来显示"距报警还有多久"，文字/状态判据没有这个概念。
_SILENCE_KINDS = (KIND_FREEZE,)


class TaskRunner(object):
    """一个监控区域 = 一块 ROI + 若干勾选的判据 + 各自的冷却状态。"""

    def __init__(self, task, cfg):
        self.task = task
        self.id = task.get('id')
        self.name = task.get('name') or self.id
        self.enabled = bool(task.get('enabled', True))
        self.rect = list(task.get('rect') or [0, 0, 0.2, 0.2])
        self.checks = dict(task.get('checks') or {})

        timing = cfg.get('timing', {})
        judge_cfg = cfg.get('judge', {})
        # V8：采样时间跟着任务走。没有写就退回全局镜像值（老配置/脚本）。
        T_s = float(task.get('T_s') or timing.get('T_s', 5) or 5)
        self._T_s = T_s             # "跟随采样周期"的那些判据要用它当节拍
        self.cooldown = float(task.get('cooldown',
                                       (cfg.get('notify') or {}).get('cooldown', 300)))
        self._last = {}            # (kind, level) -> 上次提醒时间
        self._live_state = {}      # kind -> ('alarm'|'warn', 说明) 当前异常态

        # 独立节拍：状态（压板）与文字（OCR）不必每个采样周期都跑。
        #   压板是保持型状态，1 分钟一条调度指令，改变后一直保持；
        #   文字要走 OCR，一次几百毫秒，降频对 CPU 更友好。
        # 卡死判据不进这张表——它靠相邻采样算帧差，必须跟本任务的 T_s。
        self._every = {
            KIND_STATE: float(timing.get('state_every', 0) or 0),
            KIND_TEXT: float(timing.get('text_every', 0) or 0),
        }
        # 单个区域可以覆盖全局间隔（0 = 跟随本任务的采样周期）：
        # 每块区域框的位置不同，刷新快慢也不一样，现场常要个别区域单独设节拍。
        for kind in (KIND_STATE, KIND_TEXT):
            ov = float((self.checks.get(kind) or {}).get('every', 0) or 0)
            if ov > 0:
                self._every[kind] = ov
        self._last_run = {}        # kind -> 上次真正跑判据的时间
        self._held = {}            # kind -> 上次判据原始返回值（跳帧时沿用）
        self._held_v = {}          # kind -> 上次给界面的 check_verdict
        self._last_verdict = None  # 上次汇总结果（没到采样点时原样返回）
        # 任务级采样闸：每条任务按自己的 T_s 采样，互不牵扯。
        # 以前全局只有一个 T_s，改采样周期等于把所有任务一起改，现场没法
        # "卡死 5 秒看一次、压板 30 秒看一次"。
        self._last_sample = None

        self.judges = {}
        for kind in CHECK_ORDER:
            c = self.checks.get(kind) or {}
            if not c.get('on'):
                continue
            self.judges[kind] = self._build(kind, c, T_s, judge_cfg, timing)
        # 主判据：曲线与进度条用第一条，避免多判据时曲线来回跳
        self.primary = next(iter(self.judges), None)
        # 只有"读画面内容"的判据（状态/文字）才吃时域叠加；
        # 卡死判据吃不得——它要的就是相邻采样之间的真实差分，叠加等于把
        # 差异提前抹平，会把卡死判成正常。
        self.use_stack = any(k != KIND_FREEZE for k in self.judges)

        # 卡死判据的文字证据：抽整块区域的多行文字。
        #   用途一：摆到画面下方给人看（960×544 的糊图根本看不清数字）；
        #   用途二：文字确认变了 = 画面还活着。大区域里"时间列一分钟只跳一个
        #           数字"时，整块变化占比可能低于 R_move，单靠帧差会误报。
        # 抽文字比帧差贵得多，所以按自己的间隔走（every=0 时跟随 T_s）。
        self.snap = None
        self._snap_last = None
        self._snap_every = 0.0
        fc = self.checks.get(KIND_FREEZE) or {}
        if KIND_FREEZE in self.judges and fc.get('ocr_text', True):
            self.snap = TextSnapshot(samples=2)
            self._snap_every = float(fc.get('every', 0) or 0) or T_s

    def _build(self, kind, c, T_s, judge_cfg, timing):
        if kind == KIND_FREEZE:
            return FreezeJudge(
                name=self.name, T_s=T_s,
                D=float(c.get('D', 121)),
                T_pix=float(judge_cfg.get('T_pix', 12)),
                R_move=float(judge_cfg.get('R_move', 0.015)),
                T_luma=float(judge_cfg.get('T_luma', 18)),
                T_std=float(judge_cfg.get('T_std', 3)))
        if kind == KIND_STATE:
            # 配置里存的是"判断时长 D（秒）"，判据要的是"连续几次一致"。
            # 换算用本任务的采样周期：D=30、T_s=10 就是连续 3 个采样周期，
            # 和以前 debounce=3 完全等价，但用户填的是秒，换 T_s 时不用再算。
            d = float(c.get('D', 30))
            deb = max(1, int(round(d / max(1.0, T_s))))
            return StateJudge(
                name=self.name,
                expect=c.get('expect', '投入'),
                debounce=deb,
                min_ratio=float(c.get('min_ratio', 0.02)),
                colors=c.get('colors'),
                mode=c.get('mode', 'color'),
                ref=c.get('ref', ''),
                ref_threshold=float(c.get('ref_threshold', 0.25)),
                use_blob=bool(c.get('use_blob', True)),
                # 外观基线（V9）：不枚举颜色，只比"跟正常时长一样不一样"。
                # 状态文字作为第二通道一起表决，两路任一变了都算状态变化。
                base=c.get('base'),
                appear_threshold=float(c.get('appear_threshold', 0.35)),
                # 第三通道：外观页里勾了"同时与正确状态图片比对"才生效
                use_ref=bool(c.get('use_ref', False)),
                hint_keyword=c.get('hint_keyword', ''))
        return TextJudge(
            name=self.name,
            mode=c.get('mode', 'template'),
            template=c.get('template', ''),
            keyword=c.get('keyword', ''),
            threshold=float(c.get('threshold', 0.80)),
            fuzzy=float(c.get('fuzzy', 0.82)))

    # ------------------------------------------------------------------
    def kinds_on(self):
        return [k for k in CHECK_ORDER if k in self.judges]

    def set_enabled(self, on):
        self.enabled = bool(on)
        for j in self.judges.values():
            if hasattr(j, 'reset'):
                j.reset()
        if self.snap is not None:
            self.snap.reset()
            self._snap_last = None
        self._last = {}
        self._live_state = {}
        self._last_run = {}
        self._held = {}
        self._held_v = {}
        self._last_verdict = None
        self._last_sample = None

    def _healthy(self, kind, state):
        """给界面用的三值健康度：True 正常 / False 异常 / None 无法判断。"""
        if kind == KIND_FREEZE:
            if state in ('moving', 'warmup'):
                return True
            if state == 'frozen':
                return False
            return None            # 遮挡、亮度突变：设备侧问题，不算业务异常
        if kind == KIND_STATE:
            if state in (ST_IN, ST_OUT):
                return state == self.judges[kind].expect
            if state == ST_MATCH:
                return True
            if state in (ST_DIFF, ST_UNKNOWN, ST_ABSENT):
                # 现场要求：远方压板认不出状态、或压根没上传对应状态图，
                # 都要当作异常处理（不能只是"无法判断"安静地过去）。
                return False
            return None            # 只剩初始化：等去抖
        if state == ST_IDLE:
            return True
        if state == ST_FOUND:
            return False
        return None

    def _check_verdict(self, kind, v):
        state = v.get('state', '')
        if kind == KIND_TEXT and state == ST_ABSENT:
            state = 'unconfigured'
        detail = v.get('detail') or ''
        if kind == KIND_FREEZE and not detail:
            # 冻结判据只回原始量，说明文字在这里拼。用 "125s" 而不是 "125 秒"：
            # 720p 屏上右侧详情面板只有 270 像素宽，中文单位会把"距报警 0 秒"
            # 拆成两行（Qt 的行断算法对不换行空格并不可靠）。
            detail = ('变化率 %.3f\u3000静默 %.0fs\u3000距报警 %.0fs'
                      % (float(v.get('ratio') or 0.0),
                         float(v.get('silence') or 0.0),
                         float(v.get('countdown') or 0.0)))
        return {
            'kind': kind,
            'name': KIND_NAMES.get(kind, kind),
            'state': state,
            'healthy': self._healthy(kind, v.get('state', '')),
            'detail': detail,
            'ratio': float(v.get('ratio') or 0.0),
            'silence': float(v.get('silence') or 0.0),
            'countdown': float(v.get('countdown') or 0.0),
            'text': v.get('text') or '',      # OCR 识别原文，测试台用来当证据看
            'value': v.get('value') or '',    # 判据抽出来的业务值（留作扩展）
            # 卡死判据的区域文字证据（可视化用）；其它判据为空 dict
            'evidence': v.get('evidence') or {},
            'alarm': bool(v.get('alarm')),
        }

    def _idle(self):
        return {'id': self.id, 'name': self.name, 'rect': self.rect,
                'enabled': False, 'state': 'disabled', 'label': '已停用',
                'healthy': None, 'detail': '任务已停用', 'ratio': 0.0, 'silence': 0.0,
                'countdown': 0.0, 'alarm': False, 'primary': self.primary,
                'kinds': self.kinds_on(),
                'checks': dict((k, {'kind': k, 'name': KIND_NAMES.get(k, k),
                                    'state': 'disabled', 'healthy': None,
                                    'detail': '任务已停用', 'ratio': 0.0,
                                    'silence': 0.0, 'countdown': 0.0,
                                    'alarm': False}) for k in self.judges)}

    # ------------------------------------------------------------------
    def _skip(self, kind, now, force=False):
        """这个判据本轮是否该跳过（还没到它的检测间隔）。

        间隔配成 0 的含义是"跟随采样周期 T_s"——状态/文字本来就是
        "每 T_s 秒看一眼"。这里曾写成"0 = 不跳过，于是每帧都判"，后果很重：
        回放 30fps 视频时文字判据每帧都跑一次 OCR，实测 1837 ms/帧，
        画面直接卡成幻灯片，进度条也拖不动。判据准不准之前先得让它跑得动。

        force：测试台"检测一次"这种显式动作要求"点一下就判一次"。它不在
        采样节拍上，也不受任何间隔约束——否则刚点完看到的是上一帧的旧结论，
        会被当成"判据没在工作"。
        """
        if force:
            return False
        every = self._every.get(kind, 0.0)
        if every <= 0:
            every = self._T_s
        last = self._last_run.get(kind)
        if last is None or kind not in self._held:
            return False
        if (now - last) >= every:
            return False
        # 还没定性的阶段要尽快收敛：初始化只跑一次就跳 30 秒，界面上会一直
        # 挂着"初始化"；未配置/不确定/读不出同理，用户改完配置应当马上看到结果。
        # 但"尽快"也得有下限——这些状态可能长期不消失（比如区域框错了，
        # 一直读不出值），无节制地逐帧重判会把回放拖死，所以最多 1 秒一次。
        st = (self._held_v.get(kind) or {}).get('state')
        if st in ('warmup', ST_UNKNOWN, ST_ABSENT):
            return (now - last) >= min(every, 1.0)
        return True

    def update(self, frame_bgr, now, stack=None, force=False):
        """返回 (verdict, [events])。

        stack：时域帧缓冲（见 vision/tstack.py）。状态/文字两类判据改吃
        "最近若干帧按同一块 ROI 取中位数"的图，压掉 h264 块噪声，
        深底小红字的识别率实测从 5/12 提到 8/12。卡死判据仍用原始帧。
        叠加图惰性求值：这一拍全是跳帧（还没到检测间隔）时就一个字都不算。
        force：无视采样节拍与检测间隔，本帧全部判据都判一次（测试台手动检测）。

        采样闸（V8）：每条任务按自己的 T_s 采样。没到点就直接沿用上次结论，
        但"重复提醒"照常按冷却时间走 —— 否则把某条任务的 T_s 设成 60 秒，
        它持续异常时的重复提醒也会被拖成 60 秒一次。
        """
        if not self.enabled or not self.judges:
            return self._idle(), []

        if not force and self._last_sample is not None \
                and (now - self._last_sample) < self._T_s:
            return self._held_verdict(now)
        self._last_sample = now

        roi = roi_mod.crop(frame_bgr, self.rect)
        if roi.size == 0:
            return self._unusable('区域无效'), []

        out = {}
        events = []
        roi_s = None
        stack_on = bool(self.use_stack and stack is not None and stack.ready())
        for kind, judge in self.judges.items():
            if self._skip(kind, now, force):
                # 没到检测点：沿用上次结论，但事件照常按冷却时间走，
                # 否则"压板退出后一直没恢复"会因为跳帧而不再重复提醒。
                v = self._held.get(kind)
                if v is not None:
                    out[kind] = self._held_v[kind]
                    self._emit(kind, v, now, events)
                continue

            if kind == KIND_FREEZE:
                gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY) if roi.ndim == 3 else roi
                v = judge.update(gray, now)
                v = self._freeze_evidence(roi, v, judge, now, stack, stack_on)
            else:
                src = roi
                if stack_on:
                    if roi_s is None:
                        roi_s = stack.median_crop(self.rect)
                    if roi_s is not None and roi_s.size:
                        src = roi_s
                v = judge.update(src, now)
            self._last_run[kind] = now
            self._held[kind] = v
            out[kind] = self._check_verdict(kind, v)
            self._held_v[kind] = out[kind]
            self._emit(kind, v, now, events)

        verdict = self._aggregate(out)
        self._last_verdict = verdict
        return verdict, events

    def _held_verdict(self, now):
        """还没到本任务的采样点：沿用上次结论，但重复提醒照旧按冷却时间走。

        直接返回 _idle() 会让界面一闪一闪地变成"已停用"，所以缓存上一次的
        完整判定结果；判据本身这一拍不再跑，省下来的 CPU 正是"每任务独立
        采样时间"的意义。
        """
        events = []
        for kind, v in self._held.items():
            self._emit(kind, v, now, events)
        return (self._last_verdict or self._idle()), events

    # ------------------------------------------------------------------
    def _freeze_evidence(self, roi, v, judge, now, stack, stack_on):
        """给卡死判据补上"区域文字"这层证据（可视化 + 活着/卡死的佐证）。

        抽文字比帧差贵（单次几十到几百毫秒），所以按自己的间隔走：
        every=0 时跟随采样周期；配了更大间隔就按配置来。抽到"已确认的变化"时
        调 judge.note_change 把静默起点推后——这是"文字变了就不算卡死"的落地。

        抽不出字（区域糊、框错、OCR 不可用）一律不动静默计时，交给帧差判断；
        界面上会显示"读不出"，不会假装正常。
        """
        if self.snap is None:
            return v
        due = (self._snap_last is None
               or (now - self._snap_last) >= max(1.0, self._snap_every))
        if due:
            self._snap_last = now
            src = roi
            if stack_on:
                s = stack.median_crop(self.rect)
                if s is not None and getattr(s, 'size', 0):
                    src = s
            try:
                rep = self.snap.update(src, now)
            except Exception:
                rep = self.snap.last
            if rep.get('changed') and rep.get('change_t') is not None:
                v = judge.note_change(rep['change_t'], now)
        ev = self.snap.last or {}
        v = dict(v)
        v['text'] = ev.get('text') or ''
        v['evidence'] = {
            'text': ev.get('text') or '',
            'lines': list(ev.get('lines') or []),
            'readable': bool(ev.get('readable')),
            'age': float(ev.get('age') or 0.0),
            'changed': bool(ev.get('changed')),
            'pending': bool(ev.get('pending')),
            'note': ev.get('note') or '',
            'cost_ms': float(ev.get('cost_ms') or 0.0),
        }
        return v

    def _silence_of(self, order):
        """汇总行的静默时长：优先取主判据，主判据没有静默语义再退回其它。"""
        for c in order:
            if c['kind'] == self.primary and c['kind'] in _SILENCE_KINDS:
                return float(c.get('silence') or 0.0)
        for c in order:
            if c['kind'] in _SILENCE_KINDS:
                return float(c.get('silence') or 0.0)
        return 0.0

    def _countdown_of(self, order):
        """汇总行的"距报警还有多少秒"，口径同 _silence_of。"""
        for c in order:
            if c['kind'] == self.primary and c['kind'] in _SILENCE_KINDS:
                return float(c.get('countdown') or 0.0)
        for c in order:
            if c['kind'] in _SILENCE_KINDS:
                return float(c.get('countdown') or 0.0)
        return 0.0

    def _metric_of(self, order):
        """曲线指标：跟着"主判据"走，和界面上的曲线标题、进度条口径一致。

        这里以前取的是"当前最严重那条判据"的 ratio，会出现两种难看的错位：
          · 标题写着"变化率"，画出来的却是 0——因为真正有问题的是另一条判据，
            而那条判据的原始 ratio 恒为 0（它不是像素判据）；
          · 标题和数值来自两条不同的判据，看曲线时得先猜它在说什么。
        现在统一按主判据取：
          · 卡死 -> 变化率（帧差比例，越低越像卡死）
          · 状态 -> 颜色占比
          · 文字 -> 相似度
        """
        primary = self.primary
        for c in order:
            if c['kind'] != primary:
                continue
            return float(c.get('ratio') or 0.0)
        # 主判据这一拍没出结果（刚初始化/区域无效）：退回第一条
        return float(order[0].get('ratio') or 0.0) if order else 0.0

    def _aggregate(self, checks):
        """把多个判据的结果合成一行汇总，给任务列表和详情面板用。"""
        order = [checks[k] for k in CHECK_ORDER if k in checks]
        bad = [c for c in order if c['healthy'] is False]
        unknown = [c for c in order if c['healthy'] is None]

        if bad:
            head = bad[0]
            state, healthy = head['state'], False
        elif unknown:
            head = unknown[0]
            state, healthy = head['state'], None
        elif len(order) == 1:
            head = order[0]
            state, healthy = head['state'], True
        else:
            head = order[0]
            state, healthy = '正常', True

        if len(order) <= 1:
            detail = head['detail']
            label = state
        else:
            detail = '　｜　'.join('%s·%s' % (KIND_SHORT.get(c['kind'], ''), c['detail'])
                                   for c in order)
            # 多个判据时不再重复某一条判据的状态词，改用汇总词，
            # 否则"卡死"会同时出现在判据开关和汇总徽标上，看着像重复。
            label = '异常' if bad else ('无法判断' if unknown else '正常')
        return {
            'id': self.id,
            'name': self.name,
            'rect': self.rect,
            'enabled': True,
            'kinds': [c['kind'] for c in order],
            'primary': self.primary,
            'checks': checks,
            'state': state,
            'label': label,
            'healthy': healthy,
            'detail': detail,
            'ratio': self._metric_of(order),
            # 汇总行的静默时长取"有静默语义"的判据（卡死 / 指令时间）。
            # 只有文字判据时没有静默概念，取 0 即可。
            'silence': self._silence_of(order),
            'countdown': self._countdown_of(order),
            'alarm': any(c['alarm'] for c in order),
        }

    def _unusable(self, text):
        checks = dict((k, {'kind': k, 'name': KIND_NAMES.get(k, k),
                           'state': 'warmup', 'healthy': None, 'detail': text,
                           'ratio': 0.0, 'silence': 0.0, 'countdown': 0.0,
                           'alarm': False}) for k in self.judges)
        return {'id': self.id, 'name': self.name, 'rect': self.rect,
                'enabled': True, 'kinds': self.kinds_on(),
                'primary': self.primary, 'checks': checks,
                'state': 'warmup', 'label': '初始化', 'healthy': None, 'detail': text,
                'ratio': 0.0, 'silence': 0.0, 'countdown': 0.0, 'alarm': False}

    # ------------------------------------------------------------------
    def _live(self, kind, v):
        """当前这一帧的异常态：('alarm'|'warn', 说明) 或 None（正常）。

        这里刻意看 state 而不是判据的 alarm 边沿。冻结/文字/压板三个判据的
        alarm 都只在上升沿为 True，若照搬那个信号，"冷却"就永远用不上——
        异常持续十分钟也只报一次。常驻盯屏需要的是：异常还在，就按冷却
        间隔再提醒一次；异常消失，立刻补一条"恢复"。
        """
        state = v.get('state', '')
        if kind == KIND_FREEZE:
            if state == ST_BLOCKED:
                return ('warn', '摄像头遮挡或息屏，暂不判定卡死')
            if state == 'frozen':
                return ('alarm', '数据卡死：画面 %.0f 秒无变化（判定时长 %.0f 秒）'
                        % (float(v.get('silence') or 0), float(self.judges[kind].D)))
            return None
        if kind == KIND_STATE:
            expect = self.judges[kind].expect
            mode = getattr(self.judges[kind], 'mode', 'color')
            if mode == MODE_APPEAR:
                if state == ST_DIFF:
                    # 说明里已经写清是"外观变了"还是"文字变了"，还是两者都变
                    return ('alarm', '压板状态已变：%s' % (v.get('detail') or '与正常外观不一致'))
                if state == ST_ABSENT:
                    # 「还没学基线」是**配置没做完**，不是设备出事。早前这里按严重
                    # 处理，结果一开监测、或者切换采集方式后跑到一条没学基线的任务，
                    # 屏幕上立刻弹「异常提醒」——现场第一反应是"AGC 出事了"，实际上
                    # 只是新任务还差一次"取当前画面为正常"。改成警告：横幅 + 日志 +
                    # 任务行标红都在，够醒目，但不占用报警弹窗。
                    return ('warn', '状态判据还没学"正常外观"：这块区域目前无法判定状态，'
                                    '请框好压板后点"取当前画面为正常"')
                if state == ST_UNKNOWN:
                    return ('alarm', '压板状态无法确认（读不出外观，'
                                    '请检查框选区域与画面亮度）')
                return None
            if mode == MODE_REF:
                if state == ST_DIFF:
                    thr = float(self.judges[kind].ref_threshold)
                    return ('alarm', '状态已偏离正确状态图：差异 %.2f（阈值 %.2f）'
                            % (float(v.get('diff') or 0.0), thr))
                if state == ST_ABSENT:
                    # 同上：配置缺失走警告，不弹报警窗。
                    return ('warn', '状态判据未配置：没上传"正确状态"图片，'
                                    '这块区域目前无法判定状态')
                return None
            if state in (ST_IN, ST_OUT):
                if state == expect:
                    return None
                return ('alarm', '压板状态异常：当前%s，期望%s' % (state, expect))
            if state == ST_UNKNOWN:
                return ('alarm', '压板状态无法确认（既非投入也非退出，'
                                '请检查框选区域与画面亮度）')
            return None
        if state == ST_FOUND:
            return ('alarm', '监测到指定文字：%s' % self.name)
        return None

    def _recovery_text(self, kind, v):
        state = v.get('state', '')
        if kind == KIND_FREEZE:
            return '画面已恢复变化，卡死解除'
        if kind == KIND_STATE:
            if state == ST_MATCH:
                if v.get('mode') == MODE_APPEAR:
                    return '已回到与正常外观一致'
                return '已回到与正确状态图一致'
            return '压板状态已恢复（当前%s）' % (state or '—')
        return '指定文字已消失'

    def _emit(self, kind, v, now, events):
        """异常态变化 -> 生成事件。

        规则（也是界面上"重复提醒间隔"这个参数的全部含义）：
        - 首次异常：立刻报，不受冷却限制；
        - 同一异常持续：每 cooldown 秒再提醒一次，证明"任务一直在跑"；
        - 异常消失：记一条"恢复"，并把该判据的冷却清零，
          下次再异常立刻报，不会被上一轮的 300 秒压住。
        - 提示类（遮挡、状态不确定）只报一次，不按冷却反复打扰。
        """
        live = self._live(kind, v)
        prev = self._live_state.get(kind)

        if live is None:
            if prev is not None:
                self._live_state.pop(kind, None)
                self._last.pop((kind, prev[0]), None)
                events.append({
                    'ts': now, 'time': time.strftime('%H:%M:%S'), 'level': LEVEL_RECOVER,
                    'kind': kind, 'check': kind, 'task_id': self.id,
                    'task': self.name, 'text': self._recovery_text(kind, v),
                    'shot': '',
                })
            return

        level, text = live        # level 是 'alarm' / 'warn'
        self._live_state[kind] = live
        if level == 'warn' and prev is not None:
            return                # 提示类只在出现时报一次
        if prev is not None and prev[0] == level and self.cooldown <= 0:
            return                # 间隔配成 0：只报首报（测试台、脚本用）

        key = (kind, level)
        last = self._last.get(key)
        if prev is not None and prev[0] == level and last is not None \
                and now - last < self.cooldown:
            return
        first = prev is None or prev[0] != level
        # 冷却按"发现时刻"计，但首报时间回溯到判据真正成立的时刻：
        # 采样周期只决定多久发现一次，不该把报警时间往后推一个 T_s。
        self._last[key] = now
        ts = now
        if first and kind == KIND_FREEZE:
            try:
                ts = float(v.get('trigger_t') or now)
            except (TypeError, ValueError):
                ts = now
        ev = {
            'ts': ts, 'time': time.strftime('%H:%M:%S', time.localtime(ts)),
            'level': LEVEL_SERIOUS if level == 'alarm' else LEVEL_WARN,
            'kind': kind, 'check': kind, 'task_id': self.id,
            'task': self.name, 'repeat': (not first),
            'text': text + ('' if first else '（异常仍在持续）'), 'shot': '',
        }
        # 卡死报警顺手带上"画面上现在写着什么"：值班不用去翻截图就知道
        # 是哪个值停住了，也便于和现场核对是不是框错了区域。
        if kind == KIND_FREEZE and self.snap is not None and first:
            ev['evidence'] = (self.snap.last.get('text') or '').strip()
        events.append(ev)

    def describe(self):
        return '  %-4s %-10s %-14s %-6s %s' % (
            self.id, self.name, '+'.join(KIND_NAMES.get(k, k) for k in self.kinds_on()),
            '启用' if self.enabled else '停用',
            [round(v, 3) for v in self.rect])


class Monitor(object):
    def __init__(self, cfg, grace_first=False):
        self.cfg = cfg
        # 第一拍"只判不报"：采集方式刚切、配置刚热更新、或刚点了开始监测时，
        # 画面与判据里的历史状态天然对不上（换了源、换了抓取范围、换了窗口），
        # 这一拍必然得出"全变了"。让它算一遍把状态机推进到当前画面，
        # 但把事件丢掉——否则切一次模式就弹一次"压板状态已变"。
        # 只吞第一拍，第二拍起照常报，不影响"发现即报"。
        self._grace = bool(grace_first)
        # 时域叠加的帧数：0/1 = 关闭（退回"只看当前帧"的旧行为）。
        # 放在这里而不是每个 TaskRunner 里，是因为帧只该存一份。
        judge_cfg = cfg.get('judge') or {}
        self.stack = FrameStack(int(judge_cfg.get('stack_frames', 5) or 0))
        self.tasks = [TaskRunner(t, cfg) for t in cfg.get('tasks', [])]

    def step(self, frame_bgr, now=None, force=False):
        now = time.time() if now is None else float(now)
        self.stack.push(frame_bgr, now)
        results = {}
        events = []
        for t in self.tasks:
            v, evs = t.update(frame_bgr, now, stack=self.stack, force=force)
            results[t.id] = v
            events.extend(evs)
        if self._grace and not force:
            self._grace = False
            events = []
        return {'t': now, 'tasks': results, 'events': events}

    def tick(self):
        """采集循环该以多快的节拍把帧喂进来。

        V8 起每条任务有自己的 T_s，判据自己按 T_s 节流；采集循环只需要按
        "最快那条任务"的节拍走，慢了就会让 T_s 小的任务缺采样。
        """
        ts = [t._T_s for t in self.tasks if t.enabled and t.judges]
        return min(ts) if ts else 5.0

    def enabled_count(self):
        return sum(1 for t in self.tasks if t.enabled)

    def describe(self):
        if not self.tasks:
            return '  （没有任务）'
        return '\n'.join([t.describe() for t in self.tasks])
