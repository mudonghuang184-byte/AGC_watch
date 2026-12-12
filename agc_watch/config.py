# -*- coding: utf-8 -*-
"""配置读写、版本迁移与校验（V3：一个区域可同时勾选多种判据）。

V3 相对 V2 的核心变化：
V2 里一个区域只能"选一种监测方式"（kind 单选），但现场往往一块区域要同时看
几件事——比如时钟区域既怕卡死、又想顺便看有没有异常文字。V3 把 kind 拆成
三个可独立勾选的判据（checks），同一个区域可以任意组合、同时运行：

    checks.freeze  数据是否卡死   —— 帧差状态机（分钟级）
    checks.state   状态是否变化   —— 颜色三态（投入 / 退出 / 不确定）
    checks.text    是否出现文字   —— 模板比对 + OCR 关键字（模糊匹配）

其它段保持 V2 结构：source（摄像头/桌面/回放/网络流/外部推流）、notify、store。

坐标仍然只存 0~1 的比例，不存像素，保证换分辨率不失效。
加载时强制校验采样周期，防止 T_s 配成 60 的整数倍造成周期性误报（技术方案 5.8）。
"""

import io
import json
import os

from .source import canvas as canvas_mod
from .vision.freeze import safe_sample_period

CFG_VERSION = 7

# 任务作用域：一套任务只属于一种采集方式。
#   video 外部视频/摄像头（USB 采集卡、回放文件）——坐标相对"视频画面"
#   desk  桌面采集（整屏/多块区域/指定窗口）——坐标相对"屏幕"
# 两者坐标系完全不同，混在一起会互相指错地方：拿桌面的框去卡视频画面，
# 框到的是别的像素。所以显示、运行、统计全部按当前模式过滤。
SCOPE_VIDEO = 'video'
SCOPE_DESK = 'desk'
SCOPES = (SCOPE_VIDEO, SCOPE_DESK)

# 判据类型（V2 的"任务类型"，现在降级为可勾选项）
KIND_FREEZE = 'freeze'
KIND_STATE = 'state'
KIND_TEXT = 'text'
KIND_STAMP = 'stamp'
KINDS = (KIND_FREEZE, KIND_STATE, KIND_TEXT, KIND_STAMP)
CHECK_ORDER = (KIND_FREEZE, KIND_STATE, KIND_TEXT, KIND_STAMP)

KIND_NAMES = {
    KIND_FREEZE: '数据卡死',
    KIND_STATE: '状态变化',
    KIND_TEXT: '特定文字',
    KIND_STAMP: '指令时间',
}
KIND_SHORT = {
    KIND_FREEZE: '卡死',
    KIND_STATE: '状态',
    KIND_TEXT: '文字',
    KIND_STAMP: '指令',
}


def default_checks():
    """各判据的默认参数；on=False 表示这个区域不勾选该项。"""
    return {
        # ocr_text：卡死判据同时抽取区域文字。两个用途——摆到画面下方给人看
        # （可视化），以及"文字确认变了 = 画面还活着"（大区域里只跳一个数字时，
        # 帧差变化率可能低于 R_move，靠它兜住误报）。
        # every：抽文字的间隔，0 = 跟随采样周期 T_s。
        KIND_FREEZE: {'on': False, 'D': 120, 'ocr_text': True, 'every': 0},
        # mode: 'color' 按绿/红判投入退出；'ref' 与用户上传的正确状态图比对
        KIND_STATE: {'on': False, 'mode': 'color', 'expect': '投入', 'debounce': 2,
                     'ref': '', 'ref_threshold': 0.25},
        KIND_TEXT: {'on': False, 'mode': 'template', 'template': '',
                    'keyword': '', 'threshold': 0.80, 'fuzzy': 0.82},
        # 指令时间判据：OCR 抽出画面上的"值"，比对它有没有变。
        #   field  time/number/text/custom —— 抽什么值
        #   D      静默多久算"指令未下发"
        #   samples 连续几次采到同一新值才确认"状态变了"（抗 OCR 抖动）
        #   tolerance 归一化后允许错几个字符仍算同一个值（默认 0 = 精确比较）
        KIND_STAMP: {'on': False, 'field': 'time', 'pattern': '', 'D': 120,
                     'samples': 2, 'tolerance': 0, 'every': 0},
    }


def make_task(tid, name, rect, checks=None, cooldown=300, enabled=True,
              scope=None):
    t = {'id': tid, 'name': name, 'enabled': bool(enabled),
         'rect': list(rect), 'cooldown': int(cooldown),
         'checks': default_checks()}
    # scope 决定这条任务归哪套（视频 / 桌面）。建任务时一定要写死，
    # 不能靠"当前模式"临时推断——切过去再切回来，任务会跑到另一套里去。
    if scope:
        t['scope'] = scope
    for kind, c in (checks or {}).items():
        t['checks'].setdefault(kind, {}).update(c)
    return t


DEFAULT_TASKS = [
    make_task('t1', '时钟秒位', [0.780, 0.060, 0.190, 0.070],
              {KIND_FREEZE: {'on': True, 'D': 120}}, scope=SCOPE_VIDEO),
    make_task('t2', 'AGC压板', [0.274, 0.140, 0.070, 0.038],
              {KIND_STATE: {'on': True, 'expect': '投入', 'debounce': 2}},
              scope=SCOPE_VIDEO),
    make_task('t3', '远方压板', [0.360, 0.140, 0.075, 0.038],
              {KIND_STATE: {'on': True, 'expect': '投入', 'debounce': 2}},
              scope=SCOPE_VIDEO),
    make_task('t4', '实时告警条', [0.000, 0.880, 1.000, 0.110],
              {KIND_TEXT: {'on': True, 'mode': 'ocr', 'keyword': '事故总'}},
              enabled=False, scope=SCOPE_VIDEO),
    # 调度指令下发时间列：只盯"指令时间变不变"，判卡死比盯秒位更贴近现场
    make_task('t5', '指令下发时间', [0.600, 0.300, 0.180, 0.060],
              {KIND_STAMP: {'on': True, 'field': 'time', 'D': 120, 'samples': 2}},
              enabled=False, scope=SCOPE_VIDEO),
]

DEFAULT_CONFIG = {
    'version': CFG_VERSION,
    'canvas': {'w': 1920, 'h': 1080},
    # state_every / text_every / stamp_every：这几类判据的独立检测间隔（秒），0 = 跟随 T_s。
    # 压板是"保持型"状态（调度指令 1 分钟一次，改变后一直保持），没必要 5 秒看一次；
    # 卡死判据必须跟 T_s 密集采样，所以不能把全局 T_s 拉大。
    # 指令时间判据跑 OCR，同样可以单独降频。
    'timing': {'T_s': 5, 'D_default': 120, 'fps': 10,
               'state_every': 0, 'text_every': 0, 'stamp_every': 0},
    'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3,
              # 时域叠加帧数：状态/文字/指令时间三类判据吃"最近 N 帧按 ROI 取中位数"，
              # 压掉 h264 块噪声。0 或 1 = 关闭（只看当前帧）。卡死判据永远不吃叠加。
              'stack_frames': 5},
    'source': {
        'type': 'usb',
        'usb': {'index': 0, 'width': 1920, 'height': 1080, 'fps': 10},
        'replay': {'path': '', 'speed': 6},
        # mode：full 整个显示器 / regions 屏上框的若干块（拼成一张画布）/ window 指定窗口。
        # regions 里每块存 {id, rect}：rect 是 0~1 比例，id 用来和任务一一对应
        # （一块区域就是一个监测任务，改区域时任务跟着改）。
        # rect 保留为"第一块区域"的镜像，供旧代码读取。
        # hide_self：抓屏时把本程序自己的窗口从画面里隐掉（WDA_EXCLUDEFROMCAPTURE），
        # 露出它后面的真实屏幕——AGC 和本软件同屏时，判据就不会吃到自己的界面。
        'screen': {'index': 0, 'interval': 0.2, 'mode': 'full',
                   'rect': None, 'regions': [], 'hwnd': 0, 'title': '',
                   'hide_self': True},
        'stream': {'url': ''},
        'external': {},
    },
    'tasks': [json.loads(json.dumps(t)) for t in DEFAULT_TASKS],
    'notify': {
        'popup': True, 'sound': True, 'tray': True,
        # repopup：同一异常未确认、且到了"下一次报警间隔(cooldown)"时，
        # 是否再弹一次窗（弹窗只有一个实例，新内容覆盖旧的）。
        # 关掉它就回到"只报首报，持续期间只在横幅/日志里提示"。
        'repopup': True,
        'webhook': '', 'webhook_kind': 'wecom', 'cooldown': 300,
    },
    'store': {'dir': 'events', 'save_snapshot': True,
              'log_dir': 'logs', 'keep_days': 30},
    'window': {'autostart': False},
}


# ----------------------------------------------------------------------
def _deep_merge(base, override):
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _checks_from_kind(kind, params):
    """V2 的 kind + params -> V3 的 checks（只勾选原来那一种）。"""
    params = dict(params or {})
    checks = default_checks()
    if kind not in KINDS:
        # V1 里的 alarm 等未知类型：不勾任何判据，交给上级置为停用，
        # 避免升级后凭空多出一个"卡死"判定开始报警。
        return checks
    if kind == KIND_FREEZE:
        checks[KIND_FREEZE].update({'on': True,
                                    'D': int(params.get('D', 120))})
    elif kind == KIND_STATE:
        checks[KIND_STATE].update({'on': True,
                                   'expect': params.get('expect', '投入'),
                                   'debounce': int(params.get('debounce', 2))})
        if params.get('colors'):
            checks[KIND_STATE]['colors'] = params['colors']
        if params.get('mode') in ('color', 'ref'):
            checks[KIND_STATE]['mode'] = params['mode']
        if params.get('ref'):
            checks[KIND_STATE]['ref'] = params['ref']
    else:
        checks[KIND_TEXT].update({'on': True,
                                  'mode': params.get('mode', 'template'),
                                  'template': params.get('template', ''),
                                  'keyword': params.get('keyword', ''),
                                  'threshold': float(params.get('threshold', 0.80))})
    return checks


def _migrate_v1(cfg):
    """把 V1 的 rois 转成任务（再走一遍 V2->V3）。

    历史映射：freeze -> freeze；state -> state（期望投入）；alarm(颜色条) -> text，
    但没有模板，先不勾选并在名称后加提示，避免升级后凭空报警。
    """
    rois = cfg.pop('rois', None) or []
    tasks = []
    for i, r in enumerate(rois, 1):
        kind = r.get('kind', KIND_FREEZE)
        params = r.get('params') or {}
        t = {'id': 't%d' % i,
             'name': r.get('label') or r.get('name') or ('任务%d' % i),
             'enabled': True,
             'rect': r.get('rect') or [0.1, 0.1, 0.2, 0.1],
             'cooldown': int(params.get('cooldown', 300)),
             'checks': _checks_from_kind(kind, params)}
        if kind == KIND_FREEZE:
            t['checks'][KIND_FREEZE]['D'] = int(
                params.get('D', (cfg.get('timing') or {}).get('D_default', 120)))
        elif kind not in KINDS or kind == KIND_TEXT and not params.get('template'):
            # 未知类型或没有模板的文字任务：不勾任何判据、置为停用，
            # 名称留个提示，等用户自己配置
            t['enabled'] = False
            t['name'] = t['name'] + '（待配置）'
            t['checks'] = _checks_from_kind('__none__', {})
            t['checks'][KIND_TEXT].update({'mode': 'template',
                                           'keyword': params.get('keyword', '')})
        tasks.append(t)
    if tasks:
        cfg['tasks'] = tasks
    cfg['version'] = 2
    return cfg


def _migrate_screen_regions(cfg):
    """桌面采集的区域列表：旧版"框一块"升级成"框若干块"。"""
    sc = (cfg.get('source') or {}).get('screen')
    if not isinstance(sc, dict):
        return cfg
    if (sc.get('mode') or 'full') == 'region':
        sc['mode'] = 'regions'
    regs, used = [], set()
    for r in (sc.get('regions') or []):
        rect = canvas_mod.clean_rect((r or {}).get('rect')
                                     if isinstance(r, dict) else r)
        if not rect:
            continue
        rid = str((r or {}).get('id') or '') if isinstance(r, dict) else ''
        if not rid or rid in used:
            rid = 'r%d' % (len(regs) + 1)
            while rid in used:
                rid = rid + '_'
        used.add(rid)
        regs.append({'id': rid, 'rect': rect})
    if not regs and sc.get('rect'):
        regs = [{'id': 'r1', 'rect': canvas_mod.clean_rect(sc['rect'])}]
    sc['regions'] = regs
    sc['rect'] = regs[0]['rect'] if regs else None
    if sc.get('mode') == 'regions' and not regs:
        sc['mode'] = 'full'
    return cfg


def _migrate_screen_coords(cfg, from_version):
    """V5 → V6：任务框从"拼接画布坐标"换成"整屏坐标"。

    V5 的采集帧是几块区域自上而下拼成的一张画布，任务框相对这张画布；
    V6 采集帧改成整屏原帧（框选的每块区域本身就是一个任务），任务框改为
    相对整屏。所以要按旧画布口径把每个框反算回整屏。

    反算用的两步都只在迁移里跑一次：
        1. canvas.region_boxes() 按老规则算出这块区域在旧画布上的位置；
        2. canvas.box_to_screen() 把画布坐标映射回整屏坐标。

    单块区域时旧画布就是这块区域本身，映射退化成恒等——与 V5 完全等价，
    所以"只框了一块"的现场升级后不会出现任何位移。
    """
    if from_version >= 6:
        return cfg
    sc = (cfg.get('source') or {}).get('screen')
    if not isinstance(sc, dict):
        return cfg
    regs = [r for r in (sc.get('regions') or []) if isinstance(r, dict)]
    if not regs:
        return cfg
    boxes = canvas_mod.region_boxes([r.get('rect') for r in regs])
    if len(boxes) != len(regs):
        return cfg
    by_id = dict((r['id'], (b, r['rect']))
                 for r, b in zip(regs, boxes) if r.get('id'))
    for t in cfg.get('tasks') or []:
        rid = t.get('region')
        if not rid or rid not in by_id:
            continue
        box, region = by_id[rid]
        t['rect'] = canvas_mod.box_to_screen(t.get('rect') or region,
                                             box, region)
    return cfg


def _migrate_task_scope(cfg, from_version):
    """V6 → V7：给老任务补上作用域，补齐后两套任务不会混。

    历史配置里只有一套任务（默认是 USB/回放视频那套），所以判断规则很简单：
      · 挂着 region 的任务一定是桌面区域任务，归 desk；
      · 其余按"升级那一刻的采集方式"归——现在选桌面就归 desk，否则归 video。

    这里不看版本号，只"缺了才补"：手写配置、或版本号丢了的老文件
    （_deep_merge 会把默认的版本号顶上去）也能补对。已有合法 scope 的原样保留，
    所以反复加载、回退再升级都不会把任务搬来搬去。
    """
    src = (cfg.get('source') or {}).get('type') or 'usb'
    default = SCOPE_DESK if src == 'screen' else SCOPE_VIDEO
    for t in cfg.get('tasks') or []:
        if t.get('scope') in SCOPES:
            continue
        t['scope'] = SCOPE_DESK if t.get('region') else default
    return cfg


def migrate(cfg):
    """就地升级旧配置，返回 cfg。"""
    try:
        from_version = int(cfg.get('version') or 1)
    except (TypeError, ValueError):
        from_version = 1
    if 'tasks' not in cfg and 'rois' in cfg:
        _migrate_v1(cfg)
    cfg.pop('rois', None)          # V1 字段不再保留，避免两套数据打架
    cfg.pop('kind', None)

    for i, t in enumerate(cfg.get('tasks') or []):
        t.setdefault('id', 't%d' % (i + 1))
        t.setdefault('enabled', True)
        t.setdefault('cooldown', int((cfg.get('notify') or {}).get('cooldown', 300)))
        if 'checks' not in t:
            # V2 -> V3：单个 kind + params 拆成勾选项
            t['checks'] = _checks_from_kind(t.get('kind', KIND_FREEZE),
                                            t.get('params') or {})
            t.pop('kind', None)
            t.pop('params', None)
        base = default_checks()
        merged = {}
        for kind in CHECK_ORDER:
            c = dict(base[kind])
            c.update((t['checks'] or {}).get(kind) or {})
            merged[kind] = c
        t['checks'] = merged
        t.pop('kind', None)
        t.pop('params', None)
        # 一个判据都没勾的任务没有意义，自动置为停用（配置保留，随时能重新勾）
        if not any(merged[k].get('on') for k in CHECK_ORDER):
            t['enabled'] = False
    _migrate_screen_regions(cfg)
    _migrate_screen_coords(cfg, from_version)
    _migrate_task_scope(cfg, from_version)
    cfg['version'] = CFG_VERSION
    return cfg


# ----------------------------------------------------------------------
def normalize_timing(cfg):
    """在参数入口自动避开采样混叠点，不让用户记"别填 60 的整数倍"。

    60 → 59、120 → 119，偏差不到 2%。自动改动会写进 T_s_note，
    设置页显示出来，做到"程序兜底且可追溯"。
    """
    t = cfg.setdefault('timing', {})
    try:
        raw = float(t.get('T_s', 5))
    except (TypeError, ValueError):
        raw = 5.0
    safe = safe_sample_period(raw)
    if abs(safe - raw) > 1e-6:
        t['T_s'] = safe
        t['T_s_note'] = ('原采样周期 %gs 与秒位 60 秒周期混叠，已自动改为 %gs'
                         % (raw, safe))
    else:
        t.pop('T_s_note', None)
    _normalize_stamp_tolerance(cfg)
    _normalize_stack_frames(cfg)
    return cfg


def _normalize_stack_frames(cfg):
    """时域叠加帧数归一化，并说明取值口径。

    帧数越多块噪声压得越干净，但三个副作用一起变差：
      · 跨秒鬼影概率变大（能叠进"同一秒"的帧数有限，30fps 下 5 帧才 0.17 秒）；
      · 画面切换（换源/跳转/分辨率变化）后要等满 N 帧才重新进入叠加态；
      · 内存按 N 帧的引用计，1080p 每帧 6MB，15 帧就是 90MB。
    现场实测 5 帧是拐点（识别率 5/12 → 8/12），7 帧与 5 帧持平，故上限设 15。
    """
    j = cfg.setdefault('judge', {})
    try:
        raw = j.get('stack_frames', 5)
        n = int(float(raw if raw is not None else 5))
    except (TypeError, ValueError):
        n = 5
    hi = 15
    fixed = max(0, min(n, hi))
    if fixed != n or not isinstance(raw, int):
        j['stack_frames'] = fixed
        if fixed != n:
            j['stack_note'] = ('时域叠加帧数 %s 超出 0~%d 范围，已自动改为 %d'
                               % (raw, hi, fixed))
    else:
        j.pop('stack_note', None)
    return cfg


def _normalize_stamp_tolerance(cfg):
    """取时刻时，把"字符容错"自动清零。

    原因：钟表每秒钟都在走，"15:03:22 变成 15:03:23" 只差一个字符。
    允许错 1 位就会把这一格之差当成"没变"，
    于是活着的画面反倒被判成"指令未下发"——实测容错=1 时活画面误报 4 次。
    时刻的认字问题由抽值层解决（多路投票 + 量程修复），比对层精确比就够。

    自动纠正而不是报错，是为了不因为用户填了一个"看起来合理"的数
    就让整份配置加载失败。改动的痕迹写进 stamp_tol_note，界面可见。
    """
    for task in cfg.get('tasks') or []:
        c = (task.get('checks') or {}).get(KIND_STAMP)
        if not c:
            continue
        if c.get('field') == 'time' and int(c.get('tolerance', 0) or 0):
            c['tolerance'] = 0
            c['stamp_tol_note'] = ('取时刻时字符容错不适用，已自动改为 0：'
                                   '钟表每秒钟都在走，允许错一位会把"22 变 23"当成没变')
        else:
            c.pop('stamp_tol_note', None)
    return cfg


def checks_on(task):
    """返回该任务已勾选的判据列表（按固定顺序）。"""
    checks = (task or {}).get('checks') or {}
    return [k for k in CHECK_ORDER if (checks.get(k) or {}).get('on')]


def check_params(task, kind):
    return ((task or {}).get('checks') or {}).get(kind) or {}


def set_check(task, kind, on):
    task.setdefault('checks', default_checks())
    task['checks'].setdefault(kind, dict(default_checks()[kind]))
    task['checks'][kind]['on'] = bool(on)
    return task


def validate(cfg):
    """返回 (ok, errors)。errors 是中文说明，可直接显示在界面上。"""
    errors = []
    t = cfg.get('timing', {})
    T_s = float(t.get('T_s', 5))
    # 混叠不再是"用户填错了"：加载时已由 normalize_timing 自动避开，
    # 这里只检查量纲是否合理，不把实现细节变成用户的配置负担。
    if not (0 < T_s <= 600):
        errors.append('采样周期 T_s=%s 超出 0~600 秒范围' % T_s)
    D = float(t.get('D_default', 120))
    if not (30 <= D <= 600):
        errors.append('默认判定时长 D_default=%s 超出 30~600 秒范围' % D)
    if T_s > D:
        errors.append('采样周期 T_s=%.1fs 已超过判定时长 D=%.0fs，'
                      '一个采样间隔就走完了整个判定过程，请缩小 T_s 或加大 D'
                      % (T_s, D))

    for key, label, hi in (('state_every', '状态判据检测间隔', 300),
                           ('text_every', '文字判据检测间隔', 600),
                           ('stamp_every', '指令时间判据检测间隔', 600)):
        try:
            every = float(t.get(key, 0) or 0)
        except (TypeError, ValueError):
            errors.append('%s 不是数字，请填 0 或 10~%d 之间的秒数' % (label, hi))
        else:
            if every != 0 and not (5 <= every <= hi):
                errors.append('%s=%.0fs 超出 5~%d 秒范围（填 0 表示跟随采样周期 T_s）'
                              % (label, every, hi))

    keep = int((cfg.get('store') or {}).get('keep_days', 30) or 30)
    if not (1 <= keep <= 365):
        errors.append('日志保留天数 keep_days=%s 超出 1~365 天范围' % keep)

    ids = set()
    for task in cfg.get('tasks', []):
        name = (task.get('name') or '').strip()
        tid = task.get('id')
        if not name:
            errors.append('任务 %s 的名称为空' % tid)
        if tid in ids:
            errors.append('任务 id 重复：%s' % tid)
        ids.add(tid)
        rect = task.get('rect') or []
        if len(rect) != 4 or any(v < 0 or v > 1 for v in rect):
            errors.append('任务「%s」的 rect 必须是 4 个 0~1 的比例值' % name)

        checks = task.get('checks') or {}
        for kind, c in checks.items():
            if kind not in KINDS:
                errors.append('任务「%s」出现未知判据 %s' % (name, kind))
                continue
            if not c.get('on'):
                continue
            if kind == KIND_FREEZE:
                d = float(c.get('D', D))
                if not (30 <= d <= 600):
                    errors.append('任务「%s」的判定时长 D=%s 超出 30~600 秒范围'
                                  % (name, d))
            elif kind == KIND_STATE:
                mode = c.get('mode', 'color')
                if mode not in ('color', 'ref'):
                    errors.append('任务「%s」的状态判定方式 %s 不受支持' % (name, mode))
                if mode == 'color':
                    if c.get('expect') not in ('投入', '退出'):
                        errors.append('任务「%s」的期望状态必须为 投入 或 退出' % name)
                else:
                    thr = c.get('ref_threshold', 0.25)
                    try:
                        thr = float(thr)
                    except (TypeError, ValueError):
                        errors.append('任务「%s」的参考图阈值不是数字：%s' % (name, thr))
                    else:
                        if not (0.02 <= thr <= 0.80):
                            errors.append('任务「%s」的参考图阈值 %.2f 超出 0.02~0.80 范围'
                                          % (name, thr))
                    # 参考图为空不算配置错误：刚勾上还没上传，运行时按"未配置"
                    # 走 fail-safe 提示，界面上一眼能看出缺什么
            elif kind == KIND_TEXT:
                mode = c.get('mode', 'template')
                if mode not in ('template', 'ocr'):
                    errors.append('任务「%s」的文字识别模式 %s 不受支持' % (name, mode))
                if mode == 'template' and not c.get('template'):
                    # 不算错误：刚建好还没取模板，运行时按"未配置"处理
                    pass
                if mode == 'ocr' and not (c.get('keyword') or '').strip():
                    pass
            elif kind == KIND_STAMP:
                field = c.get('field', 'time')
                if field not in ('time', 'number', 'text', 'custom'):
                    errors.append('任务「%s」的取值方式 %s 不受支持' % (name, field))
                d = float(c.get('D', D))
                if not (30 <= d <= 600):
                    errors.append('任务「%s」的判定时长 D=%s 超出 30~600 秒范围'
                                  % (name, d))
                samples = int(c.get('samples', 2) or 2)
                if not (1 <= samples <= 10):
                    errors.append('任务「%s」的对比采样次数 %s 超出 1~10 范围'
                                  % (name, samples))
                if field == 'custom' and not (c.get('pattern') or '').strip():
                    errors.append('任务「%s」选了自定义正则，但没有填写正则表达式'
                                  % name)
                tol = int(c.get('tolerance', 0) or 0)
                if not (0 <= tol <= 3):
                    errors.append('任务「%s」的字符容错 %s 超出 0~3 范围' % (name, tol))
    return (len(errors) == 0), errors


def load_config(path):
    if not os.path.exists(path):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    else:
        with io.open(path, 'r', encoding='utf-8') as f:
            user = json.load(f)
        # 迁移必须在合并默认值之前：否则默认配置里的 tasks 会先占位，
        # 旧版的 rois / kind 被静默丢弃，用户辛苦框好的区域全丢。
        if 'tasks' not in user and 'rois' in user:
            user = _migrate_v1(user)
        if 'tasks' in user:
            for tk in user['tasks']:
                if 'checks' not in tk:
                    tk['checks'] = _checks_from_kind(
                        tk.get('kind', KIND_FREEZE), tk.get('params') or {})
                    tk.pop('kind', None)
                    tk.pop('params', None)
        cfg = _deep_merge(json.loads(json.dumps(DEFAULT_CONFIG)), user)
    migrate(cfg)
    normalize_timing(cfg)
    ok, errors = validate(cfg)
    if not ok:
        raise ValueError('配置校验失败：\n  - ' + '\n  - '.join(errors))
    return cfg


def save_config(cfg, path):
    migrate(cfg)
    normalize_timing(cfg)
    ok, errors = validate(cfg)
    if not ok:
        raise ValueError('配置校验失败：\n  - ' + '\n  - '.join(errors))
    with io.open(path, 'w', encoding='utf-8') as f:
        f.write(json.dumps(cfg, ensure_ascii=False, indent=2))
    return path


# ----------------------------------------------------------------------
def task_scope(task):
    """这条任务属于哪套。老配置没写 scope 时按视频算（历史任务都是视频框的）。"""
    s = (task or {}).get('scope')
    return s if s in SCOPES else SCOPE_DESK if (task or {}).get('region') \
        else SCOPE_VIDEO


def current_scope(cfg):
    """当前采集方式对应哪套任务：桌面 -> desk，其余（USB/回放/摄像头）-> video。"""
    src = ((cfg.get('source') or {}).get('type') or 'usb')
    return SCOPE_DESK if src == 'screen' else SCOPE_VIDEO


def tasks_of(cfg, scope):
    return [t for t in cfg.get('tasks', []) if task_scope(t) == scope]


def active_tasks(cfg):
    """当前模式下的那套任务——界面显示、判据运行、统计都只看这一套。

    两套任务的坐标系不同（视频是播放器画面，桌面是整屏），把另一套也
    列出来不仅碍眼，还会让人以为"这条任务也在跑"。
    """
    return tasks_of(cfg, current_scope(cfg))


def enabled_tasks(cfg):
    return [t for t in cfg.get('tasks', []) if t.get('enabled', True)]


def task_by_id(cfg, tid):
    return next((t for t in cfg.get('tasks', []) if t.get('id') == tid), None)


def next_task_id(cfg):
    used = set(t.get('id') for t in cfg.get('tasks', []))
    i = 1
    while ('t%d' % i) in used:
        i += 1
    return 't%d' % i


# ----------------------------------------------------------------------
def screen_regions(cfg):
    """当前配置里的桌面采集区域（[{id, rect}]，已规整）。"""
    sc = (cfg.get('source') or {}).get('screen') or {}
    return [{'id': str(r.get('id') or ''), 'rect': list(r.get('rect') or [])}
            for r in (sc.get('regions') or []) if isinstance(r, dict)]


def next_region_id(cfg):
    used = set(r['id'] for r in screen_regions(cfg))
    i = 1
    while ('r%d' % i) in used:
        i += 1
    return 'r%d' % i


def region_tasks(cfg):
    """由区域派生出来的任务（task['region'] 指向区域 id）。"""
    return [t for t in cfg.get('tasks', []) if t.get('region')]
