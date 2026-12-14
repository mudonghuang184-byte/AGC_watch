# -*- coding: utf-8 -*-
"""配置读写、版本迁移与校验（V8：时间参数下放到任务、删除"指令时间"判据）。

V3 相对 V2 的核心变化：
V2 里一个区域只能"选一种监测方式"（kind 单选），但现场往往一块区域要同时看
几件事——比如时钟区域既怕卡死、又想顺便看有没有异常文字。V3 把 kind 拆成
三个可独立勾选的判据（checks），同一个区域可以任意组合、同时运行：

    checks.freeze  数据是否卡死   —— 帧差状态机（分钟级）
    checks.state   状态是否变化   —— 颜色三态（投入 / 退出 / 不确定）
    checks.text    是否出现文字   —— 模板比对 + OCR 关键字（模糊匹配）

V8 的两处硬变化（现场 2026-12-12 提出）：
  1. **删掉"指令时间"(stamp) 判据**。它和"数据卡死"在结论上重复：现场真正
     要回答的是"画面还活着 / 状态变了 / 文字出现"，而 stamp 要 OCR 抽值再跨
     采样比对，误报与漏报都来自 OCR 不稳，收益抵不过成本。
  2. **采样时间 T_s 与判断时长 D 从"系统设置"搬到每个任务**。原来全局
     D_default 只是个"新任务的初值"，老任务的 D 一旦写进配置就再也不读它，
     用户改全局 D 毫无反应（"改了又变回 121"就是这么来的）。现在每条任务
     自带 T_s，每个判据自带 D，改哪个就是哪个。

其它段保持 V2 结构：source（摄像头/桌面/回放/网络流/外部推流）、notify、store。

坐标仍然只存 0~1 的比例，不存像素，保证换分辨率不失效。
加载时强制校验采样周期，防止 T_s 配成 60 的整数倍造成周期性误报（技术方案 5.8）。
"""

import json
import math
import os
import re
import tempfile
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from .source import SOURCE_TYPES, canvas as canvas_mod
from .vision.freeze import safe_sample_period
from .vision.ocr import keywords
from . import protected
from .evidence import validate_dirs
from .alarm.notify import check_target

CFG_VERSION = 9

# 判定时长的硬约束（现场口径）：
#   · 卡死必须 ≥121 秒——调度指令一分钟一条，判定窗口短于两分钟会把
#     "一分钟才刷一次"的正常画面误判成卡死；
#   · 任何判据的判定时长都要 ≥3 倍采样周期，保证窗口内至少采到两次，
#     否则一次采样就决定结论，噪声直接变成报警。
FREEZE_MIN_D = 121
D_OVER_T_S = 3
# 同一条异常两次提醒之间最少隔 1 分钟。10 秒重弹会让值班感觉"弹窗关不掉"。
MIN_COOLDOWN = 60
T_S_MIN, T_S_MAX = 2.0, 600.0
# 新建任务的采样时间默认值。定 10 秒：卡死判据要密（10 秒看一次，121 秒窗口里
# 能采到 12 次），压板这类保持型状态也够用，且不会把 CPU 压满。
DEFAULT_T_S = 10.0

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
# V8 删掉了 stamp（指令时间）。留一个常量名只为迁移时清理旧配置里的残留，
# 它不在 KINDS 里，所以既不会被勾选、也不会进判定。
KIND_STAMP_OLD = 'stamp'
KINDS = (KIND_FREEZE, KIND_STATE, KIND_TEXT)
CHECK_ORDER = (KIND_FREEZE, KIND_STATE, KIND_TEXT)

KIND_NAMES = {
    KIND_FREEZE: '数据卡死',
    KIND_STATE: '状态变化',
    KIND_TEXT: '特定文字',
}
KIND_SHORT = {
    KIND_FREEZE: '卡死',
    KIND_STATE: '状态',
    KIND_TEXT: '文字',
}


def default_checks():
    """各判据的默认参数；on=False 表示这个区域不勾选该项。

    每个判据自带 D（判定时长，秒）：
        freeze  D=121  画面这么久没变化 = 卡死（下限 121，见 FREEZE_MIN_D）
        state   D=30   连续这么久的异常状态才认账（下限 3×T_s）
        text    即时   关键字一出现就报，没有"持续多久"的概念
    """
    return {
        # ocr_text：卡死判据同时抽取区域文字。两个用途——摆到画面下方给人看
        # （可视化），以及"文字确认变了 = 画面还活着"（大区域里只跳一个数字时，
        # 帧差变化率可能低于 R_move，靠它兜住误报）。
        # every：抽文字的间隔，0 = 跟随本任务的采样周期 T_s。
        KIND_FREEZE: {'on': False, 'D': FREEZE_MIN_D, 'ocr_text': True, 'every': 0},
        # mode: 'appear' 按外观基线判"变没变"（不挑颜色，V9 推荐）；
        #       'color' 按绿/红判投入退出（V4.6 起的兼容模式）；
        #       'ref' 与用户上传的正确状态图比对。
        # base：外观基线指纹（vision/appearance.py 生成）；base_img 是学习时
        #       存下的那张图，只用于人工核对，判定用 base。
        # hint_keyword：状态文字佐证（如"退出"/"闭锁"）。非空时与外观一起表决，
        #       两路任一变了都算状态变化 —— 颜色可能变灰/灭灯，文字一定会变。
        KIND_STATE: {'on': False, 'mode': 'appear', 'expect': '投入', 'D': 30,
                     'ref': '', 'ref_threshold': 0.25,
                     'base': None, 'base_img': '', 'appear_threshold': 0.35,
                     # use_ref：外观模式下的第三个通道——同时与"正确状态"图片比对。
                     # 默认关：整块 ROI 比像素，背景一动就红，只在画面本该一模一样的
                     # 场景下开；开了没图时按"未配置"走 fail-safe，不静默失效。
                     'use_ref': False, 'hint_keyword': ''},
        KIND_TEXT: {'on': False, 'mode': 'template', 'template': '',
                    'keyword': '', 'threshold': 0.80, 'fuzzy': 0.82},
    }


def make_task(tid, name, rect, checks=None, cooldown=300, enabled=True,
              scope=None, T_s=None):
    t = {'id': tid, 'name': name, 'enabled': bool(enabled),
         'rect': list(rect), 'cooldown': int(cooldown),
         'checks': default_checks()}
    # 每条任务有自己的采样时间。**必须无条件写上**：界面上"框一块就建一条任务"
    # 走的也是这里，而建完立刻会 validate 一次再落盘——缺这个键会被判成
    # "T_s 不是数字"，弹出"配置不合法"，新区域存不下来。
    t['T_s'] = float(T_s if T_s is not None else DEFAULT_T_S)
    # scope 决定这条任务归哪套（视频 / 桌面）。建任务时一定要写死，
    # 不能靠"当前模式"临时推断——切过去再切回来，任务会跑到另一套里去。
    if scope:
        t['scope'] = scope
    for kind, c in (checks or {}).items():
        t['checks'].setdefault(kind, {}).update(c)
    return t


# 出厂默认 **0 个任务**，让使用者自己框一块区域、建一条任务。
#
# 这软件是通用工具：分发给其他场站后，对方的 AGC 画面布局、分辨率、窗口位置
# 都和你这边不一样。预设任何坐标都必然错位——装好一开监测就会误报"数据卡死"
# 或"状态已变"，第一次接触的人只会得出一个结论：这软件乱报。
#
# 开发期用过的示例坐标（只作参考，不进出厂配置）：
#   时钟秒位    rect [0.780, 0.060, 0.190, 0.070]   freeze  D=121
#   AGC压板     rect [0.274, 0.140, 0.070, 0.038]   state   expect=投入
#   远方压板    rect [0.360, 0.140, 0.075, 0.038]   state   expect=投入
#   实时告警条  rect [0.000, 0.880, 1.000, 0.110]   text    keyword=事故总
#
# 测试夹具不要依赖这里：selftest / ui_smoke 各自用 make_task() 造自己的任务，
# 这样"出厂空任务"和"测试有数据"两件事互不影响。
DEFAULT_TASKS = []

DEFAULT_CONFIG = {
    'version': CFG_VERSION,
    'canvas': {'w': 1920, 'h': 1080},
    # timing 段只保留"判据检测间隔"（多久看一次，不影响报警时延）。
    # T_s 与 D 已经下放到每个任务（task['T_s'] / checks[kind]['D']），
    # 这里的两项只是给旧工具/旧配置兜底的镜像值，不再出现在系统设置界面上。
    'timing': {'T_s': DEFAULT_T_S, 'fps': 10,
               'state_every': 0, 'text_every': 0},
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
                   'rect': None, 'regions': [], 'hwnd': 0, 'pid': 0, 'title': '',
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
        'webhook': '', 'webhook_kind': 'wecom', 'ntfy_token': '',
        # 手机通知要不要跟着「下一次报警间隔」重复推：默认不发。
        # 第一次异常立刻推；持续中只重复弹窗/横幅，免得手机每 5 分钟响一次。
        'repeat_push': False,
        'cooldown': 300,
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
                                    'D': int(params.get('D', FREEZE_MIN_D))})
    elif kind == KIND_STATE:
        checks[KIND_STATE].update({'on': True,
                                   'expect': params.get('expect', '投入'),
                                   'D': int(params.get('D', 30))})
        if params.get('colors'):
            checks[KIND_STATE]['colors'] = params['colors']
        if params.get('mode') in ('color', 'ref'):
            checks[KIND_STATE]['mode'] = params['mode']
        if params.get('ref'):
            checks[KIND_STATE]['ref'] = params['ref']
    elif kind == KIND_TEXT:
        checks[KIND_TEXT].update({'on': True,
                                  'mode': params.get('mode', 'template'),
                                  'template': params.get('template', ''),
                                  'keyword': params.get('keyword', ''),
                                  'threshold': float(params.get('threshold', 0.80))})
    # 其它 kind（含已删除的 stamp）：一项都不勾，交给上级按"待配置"处理，
    # 升级后不会凭空多出一条开始报警的判据。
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
                params.get('D', (cfg.get('timing') or {}).get('D_default',
                                                              FREEZE_MIN_D)))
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


def _valid_rect(rect):
    return (isinstance(rect, (list, tuple)) and len(rect) == 4
            and all(type(v) in (int, float) and 0 <= v <= 1 for v in rect)
            and rect[2] > 0 and rect[3] > 0
            and rect[0] + rect[2] <= 1 + 1e-9 and rect[1] + rect[3] <= 1 + 1e-9)


def _migrate_screen_regions(cfg, from_version):
    """桌面采集的区域列表：旧版"框一块"升级成"框若干块"。"""
    sc = (cfg.get('source') or {}).get('screen')
    if not isinstance(sc, dict):
        return cfg
    raw = sc.get('regions', [])
    legacy = 'version' not in cfg or from_version < CFG_VERSION or sc.get('mode') == 'region'
    if legacy and 'regions' not in sc and sc.get('rect') is not None:
        raw = [sc['rect']]        # 显式 [] 表示刚删空，不从旧镜像恢复
    if not isinstance(raw, list):
        raise ValueError('桌面采集区域应为列表，请核对区域配置。')
    if sc.get('mode') == 'region':
        sc['mode'] = 'regions'
    regs, used = [], set()
    for index, r in enumerate(raw, 1):
        coords = r.get('rect') if isinstance(r, dict) else r
        rect = canvas_mod.clean_rect(coords) if _valid_rect(coords) else None
        if not rect:
            raise ValueError('桌面采集区域 %d 的坐标无效或越界，请重新框选。' % index)
        rid = str((r or {}).get('id') or '') if isinstance(r, dict) else ''
        if rid in used:
            raise ValueError('桌面采集区域编号重复：%s，请核对区域配置。' % rid)
        if not rid:
            rid = 'r%d' % (len(regs) + 1)
            while rid in used:
                rid = rid + '_'
        used.add(rid)
        regs.append({'id': rid, 'rect': rect})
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
    也能补对。已有合法 scope 的原样保留，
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
    # 无版本号的手写配置沿用原加载行为，不假定为拼接画布而改动坐标。
    version = str(cfg.get('version', CFG_VERSION))
    if not version.isdecimal():
        raise ValueError('配置版本号无效。')
    from_version = int(version)
    if from_version > CFG_VERSION:
        raise ValueError('配置版本 %s 高于本程序支持的版本 %d，请使用新版程序。'
                         % (version, CFG_VERSION))
    if 'tasks' not in cfg and 'rois' in cfg:
        _migrate_v1(cfg)
    cfg.pop('rois', None)          # V1 字段不再保留，避免两套数据打架
    cfg.pop('kind', None)
    # V8：指令时间判据整体删除，遗留的判定间隔也别留下，免得界面又冒出来
    (cfg.get('timing') or {}).pop('stamp_every', None)
    base_T_s = _as_float((cfg.get('timing') or {}).get('T_s'), 10.0)

    for i, t in enumerate(cfg.get('tasks') or []):
        for kind in t.get('checks') or {}:
            if kind not in CHECK_ORDER and kind != KIND_STAMP_OLD:
                raise ValueError('任务「%s」含不支持的判据 %s，请核对程序版本。'
                                 % (t.get('name') or i + 1, kind))
        t.setdefault('id', 't%d' % (i + 1))
        t.setdefault('enabled', True)
        t.setdefault('cooldown', int((cfg.get('notify') or {}).get('cooldown', 300)))
        if 'checks' not in t:
            # V2 -> V3：单个 kind + params 拆成勾选项
            t['checks'] = _checks_from_kind(t.get('kind', KIND_FREEZE),
                                            t.get('params') or {})
            t.pop('kind', None)
            t.pop('params', None)
        # V8：每任务自带采样时间。老配置没有就沿用全局 T_s（那时的口径就是全局）
        t['T_s'] = _as_float(t.get('T_s'), base_T_s)
        # V8：删掉 stamp 判据（含它自己那份 D/samples/tolerance）
        (t['checks'] or {}).pop(KIND_STAMP_OLD, None)
        # V3~V7 的状态判据用"去抖 N 个采样周期"，V8 改成"判断时长 D 秒"。
        # 换算按本任务的采样周期来：3 个周期 @10s = 30s。
        # 换算完就把 debounce 删掉：留着它，界面上改完 D 也看不出是哪个在起作用。
        st = (t['checks'] or {}).get(KIND_STATE) or {}
        if st:
            if 'D' not in st:
                try:
                    deb = int(st.get('debounce') or 2)
                except (TypeError, ValueError):
                    deb = 2
                st['D'] = max(D_OVER_T_S, int(round(deb * t['T_s'])))
            st.pop('debounce', None)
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
    _migrate_screen_regions(cfg, from_version)
    _migrate_screen_coords(cfg, from_version)
    _migrate_task_scope(cfg, from_version)
    cfg['version'] = CFG_VERSION
    return cfg


def _as_float(v, fallback):
    try:
        return float(v)
    except (TypeError, ValueError):
        return float(fallback)


# ----------------------------------------------------------------------
def normalize_timing(cfg):
    """把时间参数收敛到"能用且不违反现场口径"的范围，并留痕。

    这里的约定（都是硬口径，不是建议）：
      · 采样周期 T_s 每条任务一个，2~600 秒，60 的整数倍自动挪开 1 秒
        （避免与秒位/分钟位混叠，见 vision/freeze.safe_sample_period）；
      · 卡死判定时长 D ≥ 121 秒：调度指令一分钟一条，窗口短于两分钟会把
        "一分钟才刷一次"的正常画面判成卡死；
      · 任何判据的 D ≥ 3×T_s：保证判定窗口里至少采到两次，不让单次噪声定生死；
      · 重复提醒间隔 ≥ 60 秒：10 秒重弹会让值班觉得"弹窗关不掉"。

    一律"自动修正 + 写 note"，不抛异常：现场改一个数就让整份配置加载失败，
    比参数不合规更糟——程序会直接起不来。note 在任务弹窗里显示。
    """
    t = cfg.setdefault('timing', {})
    base_T_s = _as_float(t.get('T_s'), 10.0)
    for task in cfg.get('tasks') or []:
        _normalize_task_timing(task, base_T_s)
    # 旧代码/旧工具还在读 timing.T_s：镜像成"最快那条任务的节拍"，保证
    # 采集循环至少能以这个频率跑（判据自己再按任务 T_s 节流）。
    task_ts = [float(x.get('T_s') or base_T_s) for x in (cfg.get('tasks') or [])]
    if task_ts:
        t['T_s'] = min(task_ts)
    t.pop('T_s_note', None)
    t.pop('D_default', None)       # 全局 D 已无意义，删掉免得又被谁读走
    _normalize_stack_frames(cfg)
    n = cfg.setdefault('notify', {})
    try:
        cd = int(n.get('cooldown', MIN_COOLDOWN) or MIN_COOLDOWN)
    except (TypeError, ValueError):
        cd = MIN_COOLDOWN
    if cd < MIN_COOLDOWN:
        n['cooldown'] = MIN_COOLDOWN
        n['cooldown_note'] = ('报警间隔 %ds 小于 1 分钟，已自动改为 %ds'
                              % (cd, MIN_COOLDOWN))
    else:
        n['cooldown'] = cd
        n.pop('cooldown_note', None)
    return cfg


def _normalize_task_timing(task, base_T_s):
    """单条任务的时间参数收敛（见 normalize_timing 的口径）。"""
    ts = _as_float(task.get('T_s'), base_T_s)
    ts = max(T_S_MIN, min(T_S_MAX, ts))
    safe = safe_sample_period(ts)
    if abs(safe - ts) > 1e-6:
        task['T_s_note'] = ('原采样周期 %gs 与秒位 60 秒周期混叠，已自动改为 %gs'
                            % (ts, safe))
        ts = safe
    else:
        task.pop('T_s_note', None)
    task['T_s'] = round(ts, 2)

    need = int(math.ceil(ts * D_OVER_T_S))     # 判定窗口里至少要采到 2~3 次
    checks = task.get('checks') or {}
    fz = checks.get(KIND_FREEZE) or {}
    if fz.get('on') or 'D' in fz:
        old = int(_as_float(fz.get('D'), FREEZE_MIN_D))
        d = max(FREEZE_MIN_D, need, old)
        if d != old:
            note = []
            if d > old and FREEZE_MIN_D > old:
                note.append('卡死判定时长不得小于 %d 秒' % FREEZE_MIN_D)
            if d > old and need > old:
                note.append('判定时长需 ≥3 倍采样周期（%ds）' % need)
            fz['D_note'] = '、'.join(note) + '，已自动改为 %ds' % d
        else:
            fz.pop('D_note', None)
        fz['D'] = d
    st = checks.get(KIND_STATE) or {}
    if st.get('on') or 'D' in st:
        old = int(_as_float(st.get('D'), 30))
        d = max(need, old)
        if d != old:
            st['D_note'] = '状态判定时长不得小于 3 倍采样周期，已自动改为 %ds' % d
        else:
            st.pop('D_note', None)
        st['D'] = d

    try:
        cd = int(task.get('cooldown', MIN_COOLDOWN) or MIN_COOLDOWN)
    except (TypeError, ValueError):
        cd = MIN_COOLDOWN
    if cd < MIN_COOLDOWN:
        task['cooldown'] = MIN_COOLDOWN
        task['cooldown_note'] = ('报警间隔 %ds 小于 1 分钟，已自动改为 %ds'
                                 % (cd, MIN_COOLDOWN))
    else:
        task['cooldown'] = cd
        task.pop('cooldown_note', None)
    return task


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
    """返回 (ok, errors)。errors 是中文说明，可直接显示在界面上。

    V8 起时间参数在任务上，所以这里逐条任务校验；不合规的值在
    normalize_timing 里已经自动修正过，能走到这里的只有"修不了"的情况
    （比如根本不是数字、或远超范围）。
    """
    errors = []
    t = cfg.get('timing', {})

    for key, label, hi in (('state_every', '状态判据检测间隔', 300),
                           ('text_every', '文字判据检测间隔', 600)):
        try:
            every = float(t.get(key, 0) or 0)
        except (TypeError, ValueError):
            errors.append('%s 不是数字，请填 0 或 10~%d 之间的秒数' % (label, hi))
        else:
            if every != 0 and not (5 <= every <= hi):
                errors.append('%s=%.0fs 超出 5~%d 秒范围（填 0 表示跟随采样周期 T_s）'
                              % (label, every, hi))

    storage = cfg.get('store') or {}
    if any(not isinstance(storage[k], str) or not storage[k].strip()
           for k in ('dir', 'log_dir') if k in storage):
        errors.append('截图和日志目录应为非空路径，请核对存证设置')
    if not isinstance(storage.get('save_snapshot', True), bool):
        errors.append('保存截图开关应为布尔值，请核对存证设置')
    keep = int(storage.get('keep_days', 30) or 30)
    if not (1 <= keep <= 365):
        errors.append('日志保留天数 keep_days=%s 超出 1~365 天范围' % keep)

    ids = set()
    for task in cfg.get('tasks', []):
        name = (task.get('name') or '').strip()
        tid = task.get('id')
        if not name:
            errors.append('任务 %s 的名称为空' % tid)
        # ID 会进入模板和截图文件名；与截图目录允许的短标识一致。
        if (not isinstance(tid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', tid)
                or re.fullmatch(r'CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]', tid, re.I)):
            errors.append('任务「%s」的编号无效，请使用 1~48 位英文字母、数字、'
                          '下划线或短横线，且不能是系统保留名' % name)
        elif tid in ids:
            errors.append('任务 id 重复：%s' % tid)
        else:
            ids.add(tid)
        rect = task.get('rect') or []
        if len(rect) != 4 or any(v < 0 or v > 1 for v in rect):
            errors.append('任务「%s」的 rect 必须是 4 个 0~1 的比例值' % name)

        # 缺 T_s 不算错误：migrate 会给它补上默认值（这里只是"校验这一刻还没补"）。
        # 真给成非数字才报。
        raw_ts = task.get('T_s')
        if raw_ts is None:
            ts = DEFAULT_T_S
        else:
            try:
                ts = float(raw_ts)
            except (TypeError, ValueError):
                errors.append('任务「%s」的采样时间 T_s 不是数字：%s' % (name, raw_ts))
                ts = 0.0
        if ts and not (T_S_MIN <= ts <= T_S_MAX):
            errors.append('任务「%s」的采样时间 T_s=%.0fs 超出 %d~%d 秒范围'
                          % (name, ts, T_S_MIN, T_S_MAX))
        need = int(math.ceil(ts * D_OVER_T_S)) if ts else 0

        try:
            cd = int(task.get('cooldown', MIN_COOLDOWN) or MIN_COOLDOWN)
        except (TypeError, ValueError):
            cd = MIN_COOLDOWN
        if cd < MIN_COOLDOWN:
            errors.append('任务「%s」的报警间隔 %ds 小于 1 分钟' % (name, cd))

        checks = task.get('checks') or {}
        for kind, c in checks.items():
            if kind not in KINDS:
                errors.append('任务「%s」出现未知判据 %s' % (name, kind))
                continue
            if not c.get('on'):
                continue
            if kind == KIND_FREEZE:
                d = float(c.get('D', FREEZE_MIN_D))
                if d < FREEZE_MIN_D:
                    errors.append('任务「%s」的卡死判定时长 D=%.0fs 小于 %d 秒'
                                  % (name, d, FREEZE_MIN_D))
                if d > 3600:
                    errors.append('任务「%s」的卡死判定时长 D=%.0fs 超出 3600 秒'
                                  % (name, d))
                if need and d < need:
                    errors.append('任务「%s」的判定时长 D=%.0fs 小于 3 倍采样时间（%ds）'
                                  % (name, d, need))
            elif kind == KIND_STATE:
                d = float(c.get('D', 30))
                if need and d < need:
                    errors.append('任务「%s」的状态判定时长 D=%.0fs 小于 3 倍采样时间'
                                  '（%ds），窗口里采不满两次' % (name, d, need))
                mode = c.get('mode', 'color')
                if mode not in ('color', 'ref', 'appear'):
                    errors.append('任务「%s」的状态判定方式 %s 不受支持' % (name, mode))
                if mode == 'color':
                    if c.get('expect') not in ('投入', '退出'):
                        errors.append('任务「%s」的期望状态必须为 投入 或 退出' % name)
                elif mode == 'appear':
                    hint = c.get('hint_keyword', '')
                    if not isinstance(hint, str) or (hint and not keywords(hint)):
                        errors.append('任务「%s」请填写有效的状态文字或取消核对' % name)
                    # 没学基线不算配置错误：刚勾上还没点"取当前画面为正常"，
                    # 运行时按"未配置"走 fail-safe 提示，界面一眼能看出缺什么。
                    thr = c.get('appear_threshold', 0.35)
                    try:
                        thr = float(thr)
                    except (TypeError, ValueError):
                        errors.append('任务「%s」的外观变化阈值不是数字：%s'
                                      % (name, thr))
                    else:
                        if not (0.05 <= thr <= 0.90):
                            errors.append('任务「%s」的外观变化阈值 %.2f 超出 0.05~0.90 范围'
                                          % (name, thr))
                    base = c.get('base')
                    if base is not None and not isinstance(base, dict):
                        errors.append('任务「%s」的外观基线数据损坏，请重新学习'
                                      % name)
                    # 外观页里勾了"同时与正确状态图片比对"：阈值沿用 ref_threshold，
                    # 图缺不报错（运行时按未配置 fail-safe 提示），但阈值必须合法。
                    if c.get('use_ref'):
                        thr2 = c.get('ref_threshold', 0.25)
                        try:
                            thr2 = float(thr2)
                        except (TypeError, ValueError):
                            errors.append('任务「%s」的图片比对阈值不是数字：%s'
                                          % (name, thr2))
                        else:
                            if not (0.02 <= thr2 <= 0.80):
                                errors.append('任务「%s」的图片比对阈值 %.2f 超出 '
                                              '0.02~0.80 范围' % (name, thr2))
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
                keyword = c.get('keyword')
                if mode == 'ocr' and (not isinstance(keyword, str) or not keywords(keyword)):
                    errors.append('任务「%s」请填写至少一个有效的 OCR 关键字' % name)
    return (len(errors) == 0), errors


def _checked_config(cfg, merge_defaults=False):
    if not isinstance(cfg, dict) or not isinstance(cfg.get('tasks', []), list):
        raise ValueError('配置格式错误：配置应为对象，任务应为列表。')
    for key, default in DEFAULT_CONFIG.items():
        if isinstance(default, dict) and not isinstance(cfg.get(key, default), dict):
            raise ValueError('配置格式错误：%s 应为对象。' % key)
    source = cfg.get('source', {})
    if source.get('type', 'usb') not in dict(SOURCE_TYPES):
        raise ValueError('采集来源类型无效，请核对采集配置。')
    for kind, label in SOURCE_TYPES:
        if not isinstance(source.get(kind, {}), dict):
            raise ValueError('配置格式错误：%s 参数应为对象。' % label)
    if source.get('screen', {}).get('mode', 'full') not in ('full', 'region', 'regions', 'window'):
        raise ValueError('桌面采集方式无效，请核对采集配置。')
    try:
        # 先检查原始版本和缺失的键，避免默认 tasks/regions 掩盖旧 rois/rect。
        migrate(cfg)
        if merge_defaults:
            cfg = _deep_merge(deepcopy(DEFAULT_CONFIG), cfg)
        normalize_timing(cfg)
        ok, errors = validate(cfg)
    except (TypeError, AttributeError, KeyError, OverflowError, ValueError) as exc:
        raise ValueError('配置字段格式错误：%s' % exc) from exc
    if not ok:
        raise ValueError('配置校验失败：\n  - ' + '\n  - '.join(errors))
    return cfg


def _finite_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError('配置包含无效或超出范围的数字：%s' % value)
    return number


def _read_config(path):
    try:
        data = Path(path).read_bytes()
    except FileNotFoundError:
        if os.path.exists(os.fspath(path) + '.bak'):
            raise ValueError('主配置缺失，但仍有备份，请先核对备份。')
        return None, None
    try:
        cfg = json.loads(data.decode('utf-8'), parse_constant=_finite_number,
                         parse_float=_finite_number)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError('配置文件不是有效的 UTF-8 JSON：%s' % exc) from exc
    protected.unseal(cfg)
    return data, _checked_config(cfg, merge_defaults=True)


class ConfigLockError(OSError):
    """无法独占配置，不能启动写入方。"""


class ConfigBusyError(ConfigLockError):
    """另一个进程已持有这份配置。"""


@contextmanager
def config_lock(path):
    """GUI 与控制台在首次读取之前取得锁，原子替换主文件不影响锁。"""
    from PySide6.QtCore import QLockFile

    lock = QLockFile(os.path.realpath(path) + '.lock')
    lock.setStaleLockTime(0)   # 持续值守可达数月，不能按文件年龄抢锁
    if not lock.tryLock(0):
        if lock.error() == QLockFile.LockError.LockFailedError:
            raise ConfigBusyError('其他进程正在使用此配置，请检查托盘或控制台，退出后再试。\n%s' % path)
        raise ConfigLockError('无法锁定配置，请检查目录的写入权限和磁盘空间。\n%s' % path)
    try:
        yield
    finally:
        lock.unlock()


def load_config(path):
    _, cfg = _read_config(path)
    return cfg if cfg is not None else _checked_config(deepcopy(DEFAULT_CONFIG))


def _atomic_write(path, data):
    tmp = tempfile.NamedTemporaryFile(dir=os.path.dirname(os.path.abspath(path)),
                                      prefix='.' + os.path.basename(path) + '.',
                                      suffix='.tmp', delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def save_config(cfg, path):
    snapshot = _checked_config(deepcopy(cfg))
    # 保存前重读原件。运行期间若文件损坏，不能用内存值覆盖它或上次有效备份。
    previous, old = _read_config(path)
    # 旧目录即使不安全也允许载入后改正；不能因恢复窗口状态擅自改写存证位置。
    storage = snapshot.get('store', {})
    old_storage = (old or {}).get('store', {})
    if any(storage.get(k) != old_storage.get(k) for k in ('dir', 'log_dir', 'save_snapshot')):
        validate_dirs(Path(path).absolute().parent, storage.get('dir', 'events'),
                      storage.get('log_dir', 'logs'))
    n = snapshot.get('notify', {})
    prior = (old or {}).get('notify', {})
    # 旧配置的无效地址仅停用外发，不能阻断本地监测及无关设置的保存。
    if any(n.get(k) != prior.get(k) for k in ('webhook', 'webhook_kind', 'ntfy_token', 'approved')):
        ok, why = check_target(n.get('webhook', ''), n.get('webhook_kind', 'wecom'),
                               n.get('ntfy_token', ''), n.get('approved', ''))
        if not ok:
            raise ValueError('通知设置无效：' + why)
    sealed = previous is not None and 'protected_connections' in json.loads(previous)
    if sealed and old == snapshot:
        # DPAPI 每次产生不同密文；无改动时须保留原有备份。
        data = previous
    else:
        data = json.dumps(protected.seal(snapshot), ensure_ascii=False, indent=2,
                          allow_nan=False).encode('utf-8')
    if previous != data:
        if previous is not None:
            if not sealed and protected.has_connections(old):
                previous = json.dumps(protected.seal(old), ensure_ascii=False,
                                      indent=2, allow_nan=False).encode('utf-8')
            _atomic_write(os.fspath(path) + '.bak', previous)
        _atomic_write(path, data)
    if cfg != snapshot:
        cfg.clear()
        cfg.update(snapshot)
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
    scope = current_scope(cfg)
    tasks = tasks_of(cfg, scope)
    screen = (cfg.get('source') or {}).get('screen') or {}
    if scope == SCOPE_DESK and screen.get('mode') == 'window':
        # 区域任务永远是整屏坐标；切回整屏后再恢复，不改动任务配置。
        return [t for t in tasks if not t.get('region')]
    return tasks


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
