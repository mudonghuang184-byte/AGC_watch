# -*- coding: utf-8 -*-
"""合成画面自测：不需要摄像头、不需要现场，验证判据在分钟级参数下的行为。

跑法（在项目根目录）：
    python -m agc_watch.tools.selftest

覆盖 20 项：
  1 正常运行      -> 不应报警
  2 人为冻结      -> 报警时间回溯到"静止开始 + D"，不是 D + T_s
  3 采样混叠      -> 用 force 构造 T_s=60s 反例，证明混叠陷阱真实存在
  4 抖动采样      -> T_s=59s 时不误报
  5 ROI 外干扰    -> 不报警（鼠标/闪烁在 ROI 之外）
  6 摄像头遮挡    -> 原本有内容再变全黑才报设备异常；天生纯色要报卡死
  7 主辅聚合      -> 两区同时静默时提前报出
  8~12 三类判据同流水线、同区域多判据、任务隔离
  13 冷却与恢复   -> 持续异常按间隔重复提醒；恢复后复报
  14 日志按天存放 -> 分文件、超期清理、可回读
  15 参考图比对   -> 曝光/平移不误报，真变化才报，删图后按严重告警
  16 OCR 增强     -> 形近字/长词容错，深底亮字多路可认
 17 状态判据降频 -> 30 秒看一次不漏报不误报，填 0 恢复逐帧
 18 静态屏与时间轴 -> 纯色静止报卡死且时间=D；混叠自动规避；三类状态异常告警
                     OCR 抖动不掩盖卡死；读不出值不误报
 19 外观基线+文字  -> 绿变灰/变黄/变红/灯灭都报；同色曝光不误报；
                     外观没变文字变也报（不把颜色和状态隔离开判）
 20 图片通道      -> 外观页里勾了"同时与正确状态图片比对"后一起表决；
                     外观没变但图片对不上也报；勾了没图按未配置走
"""

import os
import sys
import time

import cv2
import numpy as np

from ..vision import roi as roi_mod
from ..vision.freeze import AggregateJudge, FreezeJudge, ST_BLOCKED, ST_FROZEN

# 秒位 ROI（在 1280x720 合成画面上，只框住秒数两个字符）
ROI_SEC = [0.728, 0.070, 0.092, 0.125]


class FakeScreen(object):
    """合成一块 AGC 风格画面：深色底 + 时钟 + ROI 外的闪烁指示。"""

    def __init__(self, w=1280, h=720, seconds_only=True):
        self.w = w
        self.h = h
        self.seconds_only = seconds_only

    def frame(self, t):
        img = np.full((self.h, self.w, 3), 22, np.uint8)
        cv2.rectangle(img, (40, 40), (420, 90), (45, 45, 45), -1)
        cv2.putText(img, 'AGC ACTIVE POWER', (52, 78), cv2.FONT_HERSHEY_SIMPLEX,
                    0.7, (150, 150, 150), 2, cv2.LINE_AA)
        # ROI 外的闪烁指示（模拟鼠标/光标/刷新灯），不应影响判定
        if int(t) // 2 % 2 == 0:
            cv2.rectangle(img, (300, 300), (360, 330), (60, 200, 255), -1)
        # 时钟
        sec = int(round(t)) % 60
        if self.seconds_only:
            cv2.putText(img, '%02d' % sec, (950, 120), cv2.FONT_HERSHEY_SIMPLEX,
                        1.4, (80, 235, 120), 3, cv2.LINE_AA)
        else:
            cv2.putText(img, '15:03:%02d' % sec, (760, 120), cv2.FONT_HERSHEY_SIMPLEX,
                        1.4, (80, 235, 120), 3, cv2.LINE_AA)
        return img


def run(judge, screen, t_end, T_s, freeze=None, occlude=None, roi=ROI_SEC):
    """按虚拟时钟逐步推进，返回 (报警时刻列表, 采样记录)。"""
    alarms = []
    records = []
    held = None
    t = 0.0
    while t <= t_end:
        frame = screen.frame(t)
        if freeze and freeze[0] <= t < freeze[1]:
            if held is None:
                held = frame.copy()
            frame = held
        else:
            held = None
        if occlude and occlude[0] <= t < occlude[1]:
            h, w = frame.shape[:2]
            x1, y1, x2, y2 = roi_mod.rect_to_px(roi, w, h)
            frame = frame.copy()
            frame[y1:y2, x1:x2] = 0          # 贴纸遮挡 / 息屏
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        r = judge.update(roi_mod.crop(gray, roi), now=t)
        records.append(r)
        if r['alarm']:
            alarms.append(t)
        t += T_s
    return alarms, records


def _w(judge, weight):
    judge.weight = float(weight)
    return judge


def run_agg(agg, screen, t_end, T_s, freeze=None, roi=ROI_SEC):
    """多 ROI 聚合推进，返回 (报警时刻列表, 主区采样记录)。"""
    alarms = []
    records = []
    names = [j.name for j in agg.judges]
    held = None
    t = 0.0
    while t <= t_end:
        frame = screen.frame(t)
        if freeze and freeze[0] <= t < freeze[1]:
            if held is None:
                held = frame.copy()
            frame = held
        else:
            held = None
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        patch = roi_mod.crop(gray, roi)
        res = agg.update(dict((n, patch) for n in names), t)
        r = dict(res['rois'][names[0]])
        r['alarm'] = res['alarm']
        records.append(r)
        if res['alarm']:
            alarms.append(t)
        t += T_s
    return alarms, records


def summarize(name, alarms, records, expect_alarm, expect_range=None):
    first = alarms[0] if alarms else None
    ok = (first is not None) == expect_alarm
    if ok and expect_alarm and expect_range:
        ok = expect_range[0] <= first <= expect_range[1]
    ratios = [r['ratio'] for r in records if r['state'] not in ('warmup',)]
    states = set(r['state'] for r in records)
    print('%-22s 报警=%s 首个报警=%s 期望=%s  ratio 均值=%.4f 状态=%s  %s'
          % (name,
             '是' if alarms else '否',
             ('%.0fs' % first) if first is not None else '-',
             '报警' if expect_alarm else '不报警',
             (sum(ratios) / len(ratios)) if ratios else -1,
             ','.join(sorted(states)),
             'PASS' if ok else 'FAIL'))
    return ok


def bench(judge, screen, roi=ROI_SEC, n=50):
    """单次判据耗时（1080p 画面 -> 裁剪 -> resize -> 差分）。"""
    gray = cv2.cvtColor(screen.frame(0), cv2.COLOR_BGR2GRAY)
    patch = roi_mod.crop(gray, roi)
    t0 = time.time()
    for i in range(n):
        judge.update(patch, now=i * 5.0)
    return (time.time() - t0) / n * 1000.0


def suite_tasks():
    """三类判据在同一条流水线上跑一遍，验证互不干扰。

    V3 起判据是"一个区域勾若干项"，这里再补一块同时勾了 卡死+文字 的区域，
    验证同一块 ROI 上的两条判据能并行推进、各自独立报警。
    """
    import os

    from ..runner import Monitor

    W, H = 640, 360
    FR = [0.060, 0.075, 0.130, 0.120]          # 计数区（每秒变）
    SR = [0.560, 0.060, 0.120, 0.150]          # 压板色块
    TR = [0.0719, 0.6167, 0.2656, 0.1222]      # 与模板等大的文字区
    MR = [0.300, 0.300, 0.200, 0.1667]         # 混合区：128x60，勾 卡死+文字
    if not os.path.isdir('tests_data'):
        os.makedirs('tests_data')
    TPL = os.path.join('tests_data', 'tpl_selftest.png')
    tpl = np.full((44, 170, 3), 255, np.uint8)
    cv2.putText(tpl, 'ALARM TEST', (4, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                (0, 0, 200), 2)
    cv2.imencode('.png', tpl)[1].tofile(TPL)

    tpl_m = np.full((60, 128, 3), 26, np.uint8)
    cv2.putText(tpl_m, 'TRIP', (26, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9,
                (60, 60, 240), 2)
    TPL_M = os.path.join('tests_data', 'tpl_multi.png')
    cv2.imencode('.png', tpl_m)[1].tofile(TPL_M)

    def frame(t):
        img = np.full((H, W, 3), 26, np.uint8)
        cnt = int(t) if t < 50 else 50          # t>=50 计数冻结
        cv2.putText(img, '%03d' % cnt, (44, 62), cv2.FONT_HERSHEY_SIMPLEX,
                    1.0, (120, 230, 160), 2)
        x1, y1, x2, y2 = roi_mod.rect_to_px(SR, W, H)
        color = (70, 205, 70) if t < 60 else (70, 70, 225)   # t>=60 压板退出
        cv2.circle(img, ((x1 + x2) // 2, (y1 + y2) // 2),
                   min(x2 - x1, y2 - y1) // 2 - 2, color, -1)
        if t >= 80:                              # t>=80 出现告警文字
            img[222:266, 46:216] = tpl
        # 混合区：t<50 有小方块在动，之后静止；t>=100 贴上模板
        mx1, my1, mx2, my2 = roi_mod.rect_to_px(MR, W, H)
        if t >= 100:
            img[my1:my2, mx1:mx2] = tpl_m
        else:
            tick = 4 + (int(t) * 4) % 100 if t < 50 else 4
            img[my1 + 20:my1 + 40, mx1 + tick:mx1 + tick + 22] = 200
        return img

    cfg = {
        'timing': {'T_s': 5, 'D_default': 30},
        'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
        'notify': {'cooldown': 0}, 'source': {'type': 'usb'},
        'tasks': [
            {'id': 'a', 'name': '计数', 'enabled': True, 'rect': FR, 'cooldown': 0,
             'checks': {'freeze': {'on': True, 'D': 30}}},
            {'id': 'b', 'name': '压板', 'enabled': True, 'rect': SR, 'cooldown': 0,
             'checks': {'state': {'on': True, 'expect': '投入', 'D': 10}}},
            {'id': 'c', 'name': '告警文字', 'enabled': True, 'rect': TR, 'cooldown': 0,
             'checks': {'text': {'on': True, 'mode': 'template', 'template': TPL,
                                 'threshold': 0.7}}},
            {'id': 'm', 'name': '混合区', 'enabled': True, 'rect': MR, 'cooldown': 0,
             'checks': {'freeze': {'on': True, 'D': 30},
                        'text': {'on': True, 'mode': 'template', 'template': TPL_M,
                                 'threshold': 0.7}}},
        ],
    }
    m = Monitor(cfg)
    events = []
    t = 0.0
    while t <= 140:
        res = m.step(frame(t), t)
        events.extend(res['events'])
        t += 5

    def first(name, level='严重'):
        ts = [e['ts'] for e in events if e['task'] == name and e['level'] == level]
        return ts[0] if ts else None

    def first_check(name, check):
        ts = [e['ts'] for e in events
              if e['task'] == name and e.get('check') == check and e['level'] == '严重']
        return ts[0] if ts else None

    ok = True
    print('%-22s 报警时刻=%s 期望≈85s  %s'
          % ('8 卡死任务', ('%.0fs' % first('计数')) if first('计数') else '-',
             'PASS' if first('计数') and 80 <= first('计数') <= 95 else 'FAIL'))
    ok &= bool(first('计数') and 80 <= first('计数') <= 95)
    print('%-22s 报警时刻=%s 期望≈65s  %s'
          % ('9 状态任务', ('%.0fs' % first('压板')) if first('压板') else '-',
             'PASS' if first('压板') and 60 <= first('压板') <= 70 else 'FAIL'))
    ok &= bool(first('压板') and 60 <= first('压板') <= 70)
    print('%-22s 报警时刻=%s 期望=80s  %s'
          % ('10 文字任务', ('%.0fs' % first('告警文字')) if first('告警文字') else '-',
             'PASS' if first('告警文字') == 80 else 'FAIL'))
    ok &= (first('告警文字') == 80)

    fz, tx = first_check('混合区', 'freeze'), first_check('混合区', 'text')
    print('%-22s 卡死=%s 文字=%s  %s'
          % ('11 同区域多判据',
             ('%.0fs' % fz) if fz else '-', ('%.0fs' % tx) if tx else '-',
             'PASS' if (fz and 70 <= fz <= 90 and tx == 100) else 'FAIL'))
    ok &= bool(fz and 70 <= fz <= 90 and tx == 100)

    # 判据之间不应互相触发：文字判据上不该冒出卡死告警，反之亦然
    cross = []
    for e in events:
        if e['level'] != '严重':
            continue
        expect = {'计数': 'freeze', '压板': 'state', '告警文字': 'text'}
        want = expect.get(e['task'])
        if want and e.get('check') != want:
            cross.append((e['task'], e.get('check')))
    print('%-22s 交叉误报=%d  %s' % ('12 任务隔离', len(cross),
                                    'PASS' if not cross else 'FAIL'))
    ok &= not cross
    return ok


def suite_cooldown():
    """冷却语义：持续异常要按间隔重复提醒；恢复后要复报警。

    这三条是"开了任务就一直在跑"的可见证据：
      1. 首次异常立刻报（不受冷却影响）；
      2. 异常持续时不沉默，每 cooldown 秒再报一次；
      3. 异常消失记一条"恢复"，且冷却清零，下次再异常立刻报。
    """
    from ..runner import Monitor

    W, H = 640, 360
    R = [0.06, 0.075, 0.13, 0.12]

    def frame(t):
        img = np.full((H, W, 3), 26, np.uint8)
        cv2.putText(img, '%03d' % (int(t) % 1000), (44, 62),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (120, 230, 160), 2)
        return img

    cfg = {
        'timing': {'T_s': 5, 'D_default': 30},
        'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
        'notify': {'cooldown': 60}, 'source': {'type': 'usb'},
        'tasks': [{'id': 'cd', 'name': '冷却验证', 'enabled': True, 'rect': R,
                   'cooldown': 60,
                   'checks': {'freeze': {'on': True, 'D': 30}}}],
    }
    m = Monitor(cfg)
    events = []
    held = None
    t = 0.0
    while t <= 420:
        frozen = (45 <= t < 200) or (300 <= t < 420)
        if frozen:
            if held is None:
                held = frame(t)          # 停在 t=45 的画面（之后一直同一帧）
            f = held
        else:
            held = None
            f = frame(t)
        events.extend(m.step(f, t)['events'])
        t += 5

    alarm_ts = [e['ts'] for e in events if e['level'] == '严重']
    recover_ts = [e['ts'] for e in events if e['level'] == '恢复']
    seg1 = [x for x in alarm_ts if x < 200]
    seg2 = [x for x in alarm_ts if x >= 300]
    first = seg1[0] if seg1 else None
    again = seg2[0] if seg2 else None
    ok = (first is not None and 75 <= first <= 90
          and len(seg1) >= 2                        # 持续异常确实重复提醒了
          and bool(recover_ts)                      # 恢复有记录
          and again is not None and 330 <= again <= 345)
    print('%-22s 首报=%s 持续提醒=%d条 恢复=%s 再报=%s  %s'
          % ('13 冷却与恢复',
             ('%.0fs' % first) if first else '-', len(seg1),
             ('%.0fs' % recover_ts[0]) if recover_ts else '-',
             ('%.0fs' % again) if again else '-', 'PASS' if ok else 'FAIL'))
    return ok


def suite_store():
    """日志按天存放、超期清理、可回读。"""
    import os
    import shutil
    import tempfile
    import time as _time
    from unittest.mock import patch

    from ..evidence import save_snapshot
    from ..store import EventStore

    root = tempfile.mkdtemp(prefix='agc_log_')
    try:
        st = EventStore(root, log_dir='logs', keep_days=3, snap_dir='events')
        for i in range(3):
            st.append({'ts': _time.time() + i, 'level': '严重',
                       'task': '任务%d' % i, 'text': '第%d条' % i, 'shot': ''})
        today = st.today_path()
        n_lines = 0
        if os.path.exists(today):
            with open(today, 'r', encoding='utf-8') as f:
                n_lines = len([ln for ln in f if ln.strip()])

        # 只有本程序新建、带目录归属的过期文件可清理；旧版同名格式保留。
        with patch.object(st, 'today', return_value='2020-01-02'), patch.object(st, 'prune'):
            owned_log = st.append({'level': '信息', 'text': '过期样本'})
        owned_shot = save_snapshot(np.zeros((8, 8, 3), np.uint8), st.snap_dir, 't1', root=root)
        old_log = os.path.join(st.log_dir, 'AGC-2020-01-01.log')
        with open(old_log, 'w', encoding='utf-8') as f:
            f.write('x\n')
        shot_dir = st.snap_dir
        old_shot = os.path.join(shot_dir, '20200101_000000_t1.jpg')
        new_shot = os.path.join(shot_dir, '29990101_000000_t1.jpg')
        keep_file = os.path.join(shot_dir, 'readme.txt')
        for p in (old_shot, new_shot, keep_file):
            with open(p, 'wb') as f:
                f.write(b'x')
        past = _time.mktime((2020, 1, 1, 0, 0, 0, 0, 0, -1))
        os.utime(old_shot, (past, past))
        os.utime(owned_shot, (past, past))

        n_log, n_shot = st.prune()
        tail = st.tail(2)
        ok = (n_lines == 3
              and (n_log, n_shot) == (1, 1)
              and not os.path.exists(owned_log) and not os.path.exists(owned_shot)
              and os.path.exists(old_log) and os.path.exists(old_shot)
              and os.path.exists(new_shot) and os.path.exists(keep_file)
              and len(tail) == 2 and tail[-1]['text'] == '第2条'
              and len(tail[-1]['time']) == 8)
        print('%-22s 今日%d条 删日志=%d 删截图=%d 回读=%d条  %s'
              % ('14 日志按天存放', n_lines, n_log, n_shot, len(tail),
                 'PASS' if ok else 'FAIL'))
        return ok
    finally:
        shutil.rmtree(root, ignore_errors=True)


def suite_state_ref():
    """状态判据的"与正确状态图片比对"：能不能在干扰下不误报、在真变化时报警。

    重点不只是"变了会不会报"，更是"没变会不会瞎报"。所以这段刻意塞进去三种
    现场最常见的干扰：
      · 摄像头自动曝光漂移（整体亮度 ±18%）
      · 画面平移 2 像素（支架微震 / 窗口被挪）
      · 参考图被删掉（用户改了目录、清了缓存）
    前者若误报，值班的人一天要跑十趟现场；后者若沉默，等于状态判据悄悄失效。
    """
    import os
    import shutil
    import tempfile

    from ..runner import Monitor

    W, H = 640, 360
    R = [0.30, 0.20, 0.34, 0.40]

    def frame(mode='normal', gain=1.0, dx=0):
        img = np.full((H, W, 3), 26, np.uint8)
        x1, y1, x2, y2 = roi_mod.rect_to_px(R, W, H)
        if mode == 'normal':
            img[y1:y2, x1:x2] = (58, 56, 52)                 # 深灰底
            cv2.rectangle(img, (x1 + 28, y1 + 46), (x1 + 108, y1 + 96),
                          (70, 205, 70), -1)                 # 绿块
            cv2.putText(img, 'IN', (x1 + 40, y1 + 130),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (200, 240, 210), 2)
        else:
            img[y1:y2, x1:x2] = (58, 56, 52)
            cv2.rectangle(img, (x1 + 28, y1 + 46), (x1 + 108, y1 + 96),
                          (70, 70, 225), -1)                 # 红块（真的变了）
            cv2.putText(img, 'OUT', (x1 + 34, y1 + 130),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.8, (250, 220, 220), 2)
        if gain != 1.0:
            img = np.clip(img.astype(np.float32) * gain, 0, 255).astype(np.uint8)
        if dx:
            m = np.float32([[1, 0, dx], [0, 1, 0]])
            img = cv2.warpAffine(img, m, (W, H), borderMode=cv2.BORDER_REPLICATE)
        return img

    tmp = tempfile.mkdtemp(prefix='agc_ref_')
    try:
        ref = os.path.join(tmp, 'ref.png')
        cv2.imencode('.png', roi_mod.crop(frame('normal'), R))[1].tofile(ref)

        cfg = {
            'timing': {'T_s': 5, 'D_default': 30},
            'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
            'notify': {'cooldown': 0}, 'source': {'type': 'usb'},
            'tasks': [{'id': 'r', 'name': '参考图', 'enabled': True, 'rect': R,
                       'cooldown': 0,
                       'checks': {'state': {'on': True, 'mode': 'ref', 'ref': ref,
                                            'ref_threshold': 0.25, 'D': 10}}}],
        }

        def run(plan):
            m = Monitor(cfg)
            evs, states = [], []
            for t, kw in plan:
                res = m.step(frame(**kw), t)
                evs.extend(res['events'])
                states.append((t, res['tasks']['r']['checks']['state']['state']))
            return evs, states, m

        # 0~55 正常 → 60~115 曝光漂移 → 120~175 平移 2px
        evs, states, _ = run([(t, {'mode': 'normal'}) for t in range(0, 60, 5)]
                             + [(t, {'mode': 'normal', 'gain': 1.18})
                                for t in range(60, 120, 5)]
                             + [(t, {'mode': 'normal', 'dx': 2})
                                for t in range(120, 180, 5)])
        noise_alarms = [e for e in evs if e['level'] == '严重']
        matched = sum(1 for _t, s in states if s == '一致')

        # 200 起真的变了 → 应在去抖后报警；340 恢复
        evs2, states2, _ = run([(t, {'mode': 'normal', 'dx': 2})
                                for t in range(180, 200, 5)]
                               + [(t, {'mode': 'bad'}) for t in range(200, 345, 5)]
                               + [(t, {'mode': 'normal', 'dx': 2})
                                  for t in range(345, 400, 5)])
        al = [e for e in evs2 if e['level'] == '严重']
        rec = [e for e in evs2 if e['level'] == '恢复']
        first = al[0]['ts'] if al else None
        diff_states = sum(1 for _t, s in states2 if s == '偏离')

        # 参考图被删：要说出来，但不按"严重报警"处理——那是配置缺失，
        # 不是设备/业务异常。走警告（横幅 + 日志 + 任务行标红），不弹报警窗。
        os.remove(ref)
        m3 = Monitor(cfg)
        res3 = m3.step(frame('normal'), 0)
        st3 = res3['tasks']['r']['checks']['state']
        alarm3 = [e for e in res3['events'] if e['level'] == '警告']
        serious3 = [e for e in res3['events'] if e['level'] == '严重']

        ok = (not noise_alarms and matched >= 30
              and first is not None and 205 <= first <= 220
              and diff_states >= 28 and bool(rec)
              and st3['state'] == '未配置' and st3['healthy'] is False
              and bool(alarm3) and not serious3)
        print('%-22s 曝光/平移误报=%d 一致帧=%d 首报=%s 偏离帧=%d 恢复=%s '
              '删图后=%s/%s  %s'
              % ('15 参考图比对', len(noise_alarms), matched,
                 ('%.0fs' % first) if first else '-', diff_states,
                 '有' if rec else '无', st3['state'],
                 '警告不弹窗' if alarm3 and not serious3 else '级别不对',
                 'PASS' if ok else 'FAIL'))
        return ok
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def suite_ocr():
    """OCR 增强与关键字容错。

    分两层，各自管一件事：
      1) 文本层：认错一个字到底该不该报。形近字（扳/板）要认，"事訛总动作"
         这种 5 字错 1 字的要认，但 3 字词错 1 字不能认——否则"事故总"会把
         "事故追"之类全拖进来，值班的人会被误报淹掉。
      2) 图像层：深底亮字（AGC 屏的典型样子）在偏暗时还能认出，且确实跑了
         多路增强。这一层需要系统 OCR，没装就跳过，不能把自检整体拉红。
    """
    from ..vision import ocr

    cases = [
        ('压扳状态异常', '压板状态异常', True, '形近字(扳/板)'),
        ('事訛总动作', '事故总动作', True, '5字错1字'),
        ('事帮总', '事故总', False, '3字错1字不命中'),
        ('有功功率 12.5MW', '事故总动作', False, '无关文本不命中'),
        ('实时告警事故总动作', '无关词|事故总', True, '多关键字任一命中'),
    ]
    bad = []
    for text, kw, want, why in cases:
        hit, _score, _seg = ocr.match(text, kw, 0.82)
        if hit != want:
            bad.append(why)
    text_ok = not bad

    img_ok, note = True, '系统 OCR 不可用，跳过图像层'
    if ocr.available():
        # 先预热：首次建 onnxruntime session + 一次推理要 3 秒左右，
        # 不预热的话下面这句 cost 断言量到的是初始化开销，不是识别开销。
        ocr.warm_up()
        base = np.full((84, 440, 3), 18, np.uint8)
        cv2.putText(base, 'AGC ALARM', (18, 58), cv2.FONT_HERSHEY_SIMPLEX,
                    1.7, (246, 246, 246), 3, cv2.LINE_AA)
        dim = np.clip(base.astype(np.float32) * 0.42, 0, 255).astype(np.uint8)
        reps = [ocr.recognize_ex(base), ocr.recognize_ex(dim)]
        texts = [r['text'].upper() for r in reps]
        hit_n = sum(1 for t in texts if 'AGC' in t or 'ALARM' in t)
        routes = min(len(r['variants']) for r in reps)
        cost = max(r['cost_ms'] for r in reps)

        # 小字是保证项：现场告警条常是 40~60px 高、里面只有 12~18px 的字。
        # 旧逻辑看 ROI 高度（>60）不放大，14px 字把"总"认成"艮"，相似度 0.71；
        # 按字高放大 + 关键字驱动择优后必须命中。用两条不同字号守住这条回归。
        small_hits = 0
        for fs in (12, 18):
            small = np.full((64, 760, 3), 18, np.uint8)
            cv2.putText(small, 'STATE ABNORMAL', (16, 42),
                        cv2.FONT_HERSHEY_SIMPLEX, fs / 28.0,
                        (246, 246, 246), 2, cv2.LINE_AA)
            r = ocr.recognize_ex(small, keyword='abnormal')
            if r['matched']:
                small_hits += 1

        # "至少跑几路"要按后端看：rapidocr 第一路就极准，命中即停是设计，
        # 强行要求它跑 3 路等于逼它白烧两秒。winocr 单路不可信，仍要求 3 路。
        rapid = ocr.status().get('backend') == 'rapidocr'
        need_routes = 1 if rapid else 3
        img_ok = (hit_n >= 1 and routes >= need_routes and cost < 2000
                  and small_hits == 2)
        note = ('深底亮字命中 %d/2，小字命中 %d/2，最少跑 %d 路（要求≥%d），'
                '最慢 %.0f ms'
                % (hit_n, small_hits, routes, need_routes, cost))

    ok = text_ok and img_ok
    print('%-22s 文本容错=%s ｜ %s  %s'
          % ('16 OCR 增强', '通过' if text_ok else ('失败：' + '、'.join(bad)),
             note, 'PASS' if ok else 'FAIL'))
    return ok


def suite_slowbeat():
    """状态判据的独立检测间隔：压板 30 秒看一次，卡死仍按 T_s 密集看。

    现场前提：调度指令一分钟下发一条，压板动作后一直保持到下一次操作，
    属于"保持型"状态，没必要每 5 秒看一次。但卡死判据靠相邻采样做帧差，
    不能跟着降频。这里验证跳帧只影响检查频次，不影响结论：
      1) 设 30 秒间隔后，判据实际执行次数明显少于采样次数；
      2) 压板在两次检查之间变化，之后的检查仍能抓到并报警（不漏报）；
      3) 全程正常时，跳帧不会凭空造出报警（不误报）；
      4) 间隔填 0 时恢复逐帧判定，行为与旧版一致。
    """
    from ..config import KIND_STATE, make_task
    from ..runner import Monitor

    green = np.zeros((120, 320, 3), np.uint8)
    green[:, :] = (40, 190, 40)
    red = np.zeros((120, 320, 3), np.uint8)
    red[:, :] = (40, 40, 200)

    def make_cfg(every):
        return {
            'timing': {'T_s': 5, 'D_default': 120, 'state_every': every},
            'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
            'notify': {'cooldown': 0},
            'tasks': [make_task('s1', 'AGC压板', [0, 0, 1, 1], {
                KIND_STATE: {'on': True, 'mode': 'color', 'expect': '投入',
                             'D': 10}}, T_s=5)],
        }

    def play(every, switch_at, total=180):
        mon = Monitor(make_cfg(every))
        judge = mon.tasks[0].judges[KIND_STATE]
        samples, first_alarm = 0, None
        for t in range(0, total + 1, 5):
            frame = red if (switch_at is not None and t >= switch_at) else green
            res = mon.step(frame, float(t))
            samples += 1
            for ev in res['events']:
                if ev['level'] == '严重' and first_alarm is None:
                    first_alarm = t
        return {'runs': judge._n, 'samples': samples,
                'alarm': first_alarm, 'state': judge.state}

    slow = play(30, 60)              # 每 30 秒看一次，t=60 压板退出
    fast = play(0, 60)               # 跟随 T_s：每 5 秒看一次
    quiet = play(30, None)           # 每 30 秒看一次，全程正常

    ok_runs = slow['runs'] < slow['samples'] * 0.5 and slow['runs'] >= 2
    ok_catch = slow['alarm'] is not None and slow['alarm'] >= 60
    ok_fast = (fast['runs'] == fast['samples']
               and fast['alarm'] is not None and fast['alarm'] < slow['alarm'])
    ok_quiet = quiet['alarm'] is None and quiet['state'] == '投入'

    ok = ok_runs and ok_catch and ok_fast and ok_quiet
    print('%-22s 执行 %d/%d 次 · 首报 t=%ss（逐帧 t=%ss）· 空转 %s  %s'
          % ('17 状态判据降频', slow['runs'], slow['samples'],
             slow['alarm'], fast['alarm'],
             '无报警' if ok_quiet else '有误报',
             'PASS' if ok else 'FAIL'))
    return ok


def suite_static_and_timing():
    """三项现场回归：静态画面卡死、报警时间不被采样推后、状态异常一律告警。"""
    from ..config import (KIND_FREEZE, KIND_STATE, make_task, normalize_timing)
    from ..runner import Monitor
    from ..vision.freeze import safe_sample_period

    judge = {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3}

    def cfg_for(task, D=30):
        # 任务级 T_s 必须和这里的 timing.T_s 对齐：判据换算"去抖几个周期"
        # 用的是任务上的 T_s，两边不一致会让下面几条断言的时刻整体漂移。
        task['T_s'] = 5.0
        return {'timing': {'T_s': 5, 'state_every': 0,
                           'text_every': 0},
                'judge': dict(judge), 'notify': {'cooldown': 0}, 'tasks': [task]}

    # 1) 用户场景：一张从一开始就不变的纯色画面。
    #    旧版把它当"摄像头遮挡"，静默计时一直清零，永远报不出卡死。
    flat = np.full((180, 320), 80, np.uint8)
    m = Monitor(cfg_for(make_task('s', '静态画面', [0, 0, 1, 1],
                                  {KIND_FREEZE: {'on': True, 'D': 30}}, cooldown=0)))
    first_ts = None
    for t in range(0, 121, 5):
        for ev in m.step(flat, float(t))['events']:
            if ev['level'] == '严重' and first_ts is None:
                first_ts = ev['ts']
    # 报警时间应当是"静止开始(0) + D(30)"，不是 +T_s 的 35
    ok_flat = first_ts is not None and abs(first_ts - 30.0) < 1e-6

    # 2) 反向边界：原本有内容的画面突然变全黑，仍要判"遮挡"而不是卡死
    rng = np.random.RandomState(7)
    textured = rng.randint(40, 210, (180, 320)).astype(np.uint8)
    black = np.zeros((180, 320), np.uint8)
    m2 = Monitor(cfg_for(make_task('s', '遮挡', [0, 0, 1, 1],
                                   {KIND_FREEZE: {'on': True, 'D': 30}}, cooldown=0)))
    events = []
    for t in range(0, 121, 5):
        events.extend(m2.step(textured if t < 20 else black, float(t))['events'])
    blocked = [e for e in events if '遮挡' in e.get('text', '')]
    ok_block = bool(blocked) and not any(e['level'] == '严重' for e in events)

    # 3) 混叠点在参数入口自动避开，用户不需要记规则
    vals = [(60, 59), (120, 119), (30, 30), (59, 59)]
    ok_period = all(safe_sample_period(a) == b for a, b in vals)
    #    V8 起 T_s 在任务上，所以这里也按任务验：60 -> 59 且留痕。
    raw_cfg = {'timing': {'T_s': 60},
               'tasks': [make_task('z', '混叠', [0, 0, 1, 1], {}, T_s=60)]}
    normalize_timing(raw_cfg)
    ok_norm = (raw_cfg['tasks'][0]['T_s'] == 59
               and bool(raw_cfg['tasks'][0].get('T_s_note')))

    # 4) 状态认不出 / 没上传参考图，都要发严重告警
    gray = np.full((120, 320, 3), 90, np.uint8)
    m3 = Monitor(cfg_for(make_task('u', '远方压板', [0, 0, 1, 1],
                                   {KIND_STATE: {'on': True, 'mode': 'color',
                                                 'expect': '投入',
                                                 'D': 5}}, cooldown=0)))
    ev3, st3 = [], None
    for t in range(0, 31, 5):
        r = m3.step(gray, float(t))
        ev3.extend(r['events'])
        st3 = r['tasks']['u']['checks']['state']
    ok_unknown = (st3['state'] == '不确定' and st3['healthy'] is False
                  and any(e['level'] == '严重' for e in ev3))

    green = np.zeros((120, 320, 3), np.uint8)
    green[:, :] = (40, 190, 40)
    m4 = Monitor(cfg_for(make_task('a', '远方压板', [0, 0, 1, 1],
                                   {KIND_STATE: {'on': True, 'mode': 'ref',
                                                 'ref': 'no_such_ref.png',
                                                 'ref_threshold': 0.25,
                                                 'D': 5}}, cooldown=0)))
    ev4 = []
    for t in range(0, 31, 5):
        ev4.extend(m4.step(green, float(t))['events'])
    # 缺图属于"配置没做完"，按警告上报（横幅 + 日志 + 任务行标红），
    # 不占报警弹窗——否则换一次采集方式就弹一次"异常提醒"，现场会以为设备出事。
    ok_absent = any(e['level'] == '警告' and '未配置' in e.get('text', '') for e in ev4)

    ok = (ok_flat and ok_block and ok_period and ok_norm
          and ok_unknown and ok_absent)
    print('%-22s 静态报警=%ss 遮挡不误报=%s 混叠自动规避=%s/%s '
          '不确定告警=%s 缺图告警=%s  %s'
          % ('18 静态屏与时间轴', first_ts, '是' if ok_block else '否',
             '是' if ok_period else '否', '是' if ok_norm else '否',
             '是' if ok_unknown else '否', '是' if ok_absent else '否',
             'PASS' if ok else 'FAIL'))
    return ok


def suite_state_appear():
    """外观基线：不挑颜色的"变没变"，以及与状态文字的联合表决。

    现场口径（2026-12-13）：压板退出不一定是绿变红，可能变灰、变黄，甚至灯灭；
    颜色和状态文字也不该各判各的。所以这几条是硬要求——
      · 绿 -> 灰 / 黄 / 红 / 灯灭  必须报（按颜色判时"灰"只会给"不确定"）
      · 同色 + 曝光漂移            不许报（一天十趟现场就是这么来的）
      · 外观没变但文字变了        必须报（文字是最直接的状态证据）
      · 外观变了但文字没变        也要报，并说明"仅外观变化，请核对"
    """
    from ..runner import Monitor
    from ..vision import appearance
    from ..vision.state import MODE_APPEAR, ST_ABSENT, ST_DIFF, ST_MATCH, StateJudge

    W, H = 640, 360
    R = [0.30, 0.20, 0.34, 0.40]
    IX, IY, IW, IH = 28, 46, 60, 40          # 指示块在 ROI 内的位置

    def frame(kind='in', gain=1.0):
        img = np.full((H, W, 3), 26, np.uint8)
        x1, y1, x2, y2 = roi_mod.rect_to_px(R, W, H)
        img[y1:y2, x1:x2] = (52, 50, 48)                      # ROI 底色
        tone = {'in': (70, 200, 70), 'out': (70, 70, 225),
                'gray': (150, 150, 150), 'yellow': (60, 210, 230)}
        if kind in tone:                                       # 'dark' = 灯灭
            cv2.rectangle(img, (x1 + IX, y1 + IY),
                          (x1 + IX + IW, y1 + IY + IH), tone[kind], -1)
        if gain != 1.0:
            img = np.clip(img.astype(np.float32) * gain, 0, 255).astype(np.uint8)
        return img

    base = appearance.fingerprint(roi_mod.crop(frame('in'), R))

    def one(kind, gain=1.0, **kw):
        j = StateJudge(name='压板', mode=MODE_APPEAR, base=kw.pop('base', base),
                       debounce=1, warmup_samples=0, **kw)
        return j.update(roi_mod.crop(frame(kind, gain), R), 1.0)

    v_same = one('in')
    v_gain = one('in', gain=1.12)
    v_gray = one('gray')
    v_yellow = one('yellow')
    v_out = one('out')
    v_dark = one('dark')
    v_no_base = one('in', base=None)

    ok_same = v_same['state'] == ST_MATCH
    ok_gain = v_gain['state'] == ST_MATCH
    ok_gray = v_gray['state'] == ST_DIFF and '颜色' in v_gray['detail']
    ok_yellow = v_yellow['state'] == ST_DIFF
    ok_out = v_out['state'] == ST_DIFF
    ok_dark = v_dark['state'] == ST_DIFF and '目标消失' in v_dark['detail']
    ok_no_base = v_no_base['state'] == ST_ABSENT

    # 文字通道：命中/未命中/未核对 三种表决结果
    v_text_hit = one('in', hint_fn=lambda roi: True)
    v_text_miss = one('gray', hint_fn=lambda roi: False)
    v_text_na = one('gray', hint_fn=lambda roi: None)
    ok_hit = v_text_hit['state'] == ST_DIFF and '文字' in v_text_hit['detail']
    ok_miss = v_text_miss['state'] == ST_DIFF and '请核对' in v_text_miss['detail']
    ok_na = v_text_na['state'] == ST_DIFF and '未核对' in v_text_na['detail']

    # 端到端：0~60 正常 -> 60~100 变灰 -> 100 起恢复，走完整的 Monitor 链路
    cfg = {'timing': {'T_s': 5}, 'judge': {'stack_frames': 0},
           'notify': {'cooldown': 0},
           'tasks': [{'id': 'p', 'name': '压板', 'enabled': True, 'rect': R,
                      'cooldown': 0, 'T_s': 5,
                      'checks': {'state': {'on': True, 'mode': 'appear',
                                           'base': base,
                                           'appear_threshold': 0.35, 'D': 10}}}]}
    m = Monitor(cfg)
    evs = []
    for t in range(0, 140, 5):
        kind = 'in' if (t < 60 or t >= 100) else 'gray'
        evs.extend(m.step(frame(kind), float(t))['events'])
    alarm_t = [e['ts'] for e in evs
               if e['level'] == '严重' and '压板状态已变' in e.get('text', '')]
    back = [e for e in evs if e['level'] == '恢复']
    ok_alarm = bool(alarm_t) and 60 <= min(alarm_t) <= 75
    ok_back = bool(back) and min(e['ts'] for e in back) <= 110

    ok = (ok_same and ok_gain and ok_gray and ok_yellow and ok_out and ok_dark
          and ok_no_base and ok_hit and ok_miss and ok_na and ok_alarm and ok_back)
    print('%-22s 同图=%s 曝光=%s 变灰=%s 变黄=%s 变红=%s 灯灭=%s 缺基线=%s '
          '文字命中=%s 文字未变=%s 未核对=%s 报警@%s 恢复=%s  %s'
          % ('19 外观基线+文字',
             '是' if ok_same else '否', '是' if ok_gain else '否',
             '是' if ok_gray else '否', '是' if ok_yellow else '否',
             '是' if ok_out else '否', '是' if ok_dark else '否',
             '是' if ok_no_base else '否', '是' if ok_hit else '否',
             '是' if ok_miss else '否', '是' if ok_na else '否',
             min(alarm_t) if alarm_t else '—',
             '是' if ok_back else '否', 'PASS' if ok else 'FAIL'))
    return ok


def suite_state_appear_ref():
    """外观页的第三通道：与"正确状态"图片比对，和外观、文字一起表决。

    现场诉求（2026-12-13）：状态页既然已经在"外观 + 状态文字"联合判，
    图片也应该一起参与，而不是另起一种互相排斥的"判定方式"。这里验四件事：
      · 三路都正常 -> 一致，说明里能看到图片差异数值
      · 外观没变、图片对不上 -> 也要报（图片通道单独能起作用）
      · 勾了图片却没有图 -> 未配置（fail-safe，不静默失效）
      · 没勾图片时路径写错也不影响判定（老配置不受影响）
    """
    import shutil
    import tempfile
    from ..vision import appearance, refcmp
    from ..vision.state import (MODE_APPEAR, ST_ABSENT, ST_DIFF, ST_MATCH,
                                StateJudge)

    W, H = 640, 360
    R = [0.30, 0.20, 0.34, 0.40]
    IX, IY, IW, IH = 28, 46, 60, 40

    def frame(kind='in'):
        img = np.full((H, W, 3), 26, np.uint8)
        x1, y1, x2, y2 = roi_mod.rect_to_px(R, W, H)
        img[y1:y2, x1:x2] = (52, 50, 48)
        tone = {'in': (70, 200, 70), 'gray': (150, 150, 150)}
        if kind in tone:
            cv2.rectangle(img, (x1 + IX, y1 + IY),
                          (x1 + IX + IW, y1 + IY + IH), tone[kind], -1)
        return img

    roi_in = roi_mod.crop(frame('in'), R)
    base = appearance.fingerprint(roi_in)
    tmpdir = tempfile.mkdtemp(prefix='agc_ref_')
    try:
        ref_in = os.path.join(tmpdir, 'ref_in.png')
        ref_gray = os.path.join(tmpdir, 'ref_gray.png')
        missing = os.path.join(tmpdir, 'not_exist.png')
        ok_save = (refcmp.save_ref(roi_in, ref_in)
                   and refcmp.save_ref(roi_mod.crop(frame('gray'), R), ref_gray))

        def one(kind, **kw):
            j = StateJudge(name='压板', mode=MODE_APPEAR,
                           base=kw.pop('base', base), debounce=1,
                           warmup_samples=0, ref_threshold=0.25, **kw)
            return j, j.update(roi_mod.crop(frame(kind), R), 1.0)

        _, v_ok = one('in', use_ref=True, ref=ref_in)
        # 当前还是绿的（外观没变），但"正确状态图"记的是灰的 -> 图片通道单独报
        _, v_img = one('in', use_ref=True, ref=ref_gray)
        _, v_gray = one('gray', use_ref=True, ref=ref_in)
        j_noimg, v_noimg = one('in', use_ref=True, ref=missing)
        j_ignore, v_ignore = one('in', use_ref=False, ref=missing)

        ok_ok = v_ok['state'] == ST_MATCH and '图片差异' in v_ok['detail']
        ok_img = (v_img['state'] == ST_DIFF
                  and '图片差异' in v_img['detail']
                  and v_img.get('ref_ok') is False)
        ok_gray = v_gray['state'] == ST_DIFF
        ok_noimg = v_noimg['state'] == ST_ABSENT and not j_noimg.ready()
        ok_ignore = v_ignore['state'] == ST_MATCH and j_ignore.ready()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    ok = ok_save and ok_ok and ok_img and ok_gray and ok_noimg and ok_ignore
    print('%-22s 存图=%s 三路一致=%s 仅图片不一致=%s 外观也变=%s '
          '缺图=%s 未启用=%s  %s'
          % ('20 图片通道', '是' if ok_save else '否',
             '是' if ok_ok else '否', '是' if ok_img else '否',
             '是' if ok_gray else '否', '是' if ok_noimg else '否',
             '是' if ok_ignore else '否', 'PASS' if ok else 'FAIL'))
    return ok


def suite_notify():
    """外部通知：地址规整、地址校验、手机上到底会不会重复响。

    现场两次真事：
      1. 地址被写成 `ps://ntfy.sh/xxx`（粘贴时前几个字符丢了）、接口类型还留着
         "企业微信" —— 发出去是企微报文，ntfy 返回 400，手机一条也收不到，
         而界面上没有任何提示；
      2. 异常持续时每 5 分钟推一次手机，值班第一个动作就是把通知关掉，
         真出事那次反而漏掉。所以默认"只发首报"。
    """
    from unittest.mock import patch
    from ..alarm.notify import Notifier, _ntfy_payload, approval_key, check_url, normalize_url

    ok_url = (normalize_url('https://ntfy.sh/agc-x1') == 'https://ntfy.sh/agc-x1'
              and normalize_url('ps://ntfy.sh/agc-x1') == 'https://ntfy.sh/agc-x1'
              and normalize_url('ntfy.sh/agc-x1') == 'https://ntfy.sh/agc-x1'
              and normalize_url('  https://ntfy.sh/agc-x1\n') == 'https://ntfy.sh/agc-x1'
              and normalize_url('') == '')

    ok_check = (check_url('', 'wecom') == (True, '')
                and check_url('https://ntfy.sh/agc-x1', 'ntfy')[0]
                and not check_url('https://ntfy.sh/', 'ntfy')[0]
                and not check_url('https://ntfy.sh/agc-x1', 'wecom')[0]
                and not check_url('ftp://foo', 'generic')[0])

    ev = {'level': '严重', 'time': '10:00:00', 'task': '区域 secret', 'kind': 'freeze',
          'task_id': 't2', 'text': 'secret OCR', 'shot': 'C:/secret/x.jpg'}
    url = 'https://example.invalid/agc-x1'
    n = Notifier({'notify': {'webhook': url, 'webhook_kind': 'ntfy',
                             'approved': approval_key(url, 'ntfy')}})
    # 只测入队与实际 ntfy 编码，不启动发送线程，不访问网络。
    with patch.object(n.webhook, '_ensure_thread'):
        ok_first = n.notify(ev) is True
        ok_repeat = n.notify(dict(ev, repeat=True)) is False
        n.repeat_push = True
        ok_repeat_on = n.notify(dict(ev, repeat=True)) is True
        ok_recover = n.notify(dict(ev, level='恢复')) is False
    payload = _ntfy_payload(n.webhook._q.get_nowait()[-1])
    ok_noshot = 'secret' not in str(payload) and '任务 2' in payload['title']

    ok = (ok_url and ok_check and ok_first and ok_repeat and ok_repeat_on
          and ok_recover and ok_noshot)
    print('%-22s 地址规整=%s 地址校验=%s 首报=%s 持续不重推=%s 勾选后重推=%s '
          '恢复不发=%s 无截图泄漏=%s  %s'
          % ('20 外部通知通道', '是' if ok_url else '否',
             '是' if ok_check else '否', '是' if ok_first else '否',
             '是' if ok_repeat else '否', '是' if ok_repeat_on else '否',
             '是' if ok_recover else '否', '是' if ok_noshot else '否',
             'PASS' if ok else 'FAIL'))
    return ok


def main():
    screen = FakeScreen()
    T_s, D = 5.0, 120.0
    all_ok = True
    print('合成画面 1280x720，秒位 ROI=%s，T_s=%.0fs，D=%.0fs' % (ROI_SEC, T_s, D))
    print('-' * 110)

    # 1 正常运行
    j = FreezeJudge('normal', T_s=T_s, D=D)
    a, rec = run(j, screen, 600, T_s)
    all_ok &= summarize('1 正常运行', a, rec, False)

    # 2 人为冻结：t=120 起冻结 200 秒，期望在 120+D+T_s 附近报警
    j = FreezeJudge('frozen', T_s=T_s, D=D)
    a, rec = run(j, screen, 600, T_s, freeze=(120, 400))
    all_ok &= summarize('2 人为冻结', a, rec, True, (235, 250))

    # 3 采样混叠：T_s=60s（绕过校验，仅为演示）。ratio 恒为 0，正常画面被判冻结
    j = FreezeJudge('alias', T_s=60, D=D, force=True)
    a, rec = run(j, screen, 600, 60)
    all_ok &= summarize('3 混叠 T_s=60s', a, rec, True, (170, 190))

    # 4 抖动采样：T_s=59s
    j = FreezeJudge('jitter', T_s=59, D=D)
    a, rec = run(j, screen, 600, 59)
    all_ok &= summarize('4 抖动 T_s=59s', a, rec, False)

    # 5 ROI 外干扰（画面里已有 ROI 外闪烁块）
    j = FreezeJudge('outside', T_s=T_s, D=D)
    a, rec = run(j, screen, 600, T_s)
    all_ok &= summarize('5 ROI 外干扰', a, rec, False)

    # 6 摄像头遮挡
    j = FreezeJudge('blocked', T_s=T_s, D=D)
    a, rec = run(j, screen, 600, T_s, occlude=(200, 600))
    blocked = any(r['state'] == ST_BLOCKED for r in rec)
    frozen = any(r['state'] == ST_FROZEN for r in rec)
    ok = blocked and not frozen
    all_ok &= ok
    print('%-22s 遮挡态出现=%s AGC卡死误报=%s  %s'
          % ('6 摄像头遮挡', '是' if blocked else '否', '是' if frozen else '否',
             'PASS' if ok else 'FAIL'))

    # 7 多区域聚合：主区(1.0)+辅区(0.5) 同时静默，应在 0.6D 处提前报出
    agg = AggregateJudge([_w(FreezeJudge('main', T_s=T_s, D=D), 1.0),
                          _w(FreezeJudge('aux', T_s=T_s, D=D), 0.5)])
    a, rec = run_agg(agg, screen, 600, T_s, freeze=(120, 400))
    all_ok &= summarize('7 主辅同时静默', a, rec, True, (190, 200))

    all_ok &= suite_tasks()
    all_ok &= suite_cooldown()
    all_ok &= suite_store()
    all_ok &= suite_state_ref()
    all_ok &= suite_state_appear()
    all_ok &= suite_state_appear_ref()
    all_ok &= suite_ocr()
    all_ok &= suite_slowbeat()
    all_ok &= suite_static_and_timing()
    all_ok &= suite_notify()

    print('-' * 110)
    ms = bench(FreezeJudge('bench', T_s=T_s, D=D), screen)
    print('单次判据耗时 %.2f ms（要求 < 100 ms）%s'
          % (ms, 'PASS' if ms < 100 else 'FAIL'))

    print('-' * 110)
    print('总体：%s' % ('全部通过' if all_ok else '存在失败项'))
    return 0 if all_ok else 1


if __name__ == '__main__':
    sys.exit(main())
