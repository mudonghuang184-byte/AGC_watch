# -*- coding: utf-8 -*-
"""合成画面自测：不需要摄像头、不需要现场，验证判据在分钟级参数下的行为。

跑法（在项目根目录）：
    python -m agc_watch.tools.selftest

覆盖 18 项：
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
 19 指令时间判据 -> 值在变不误报；值停住按 D 报警且时间回溯；
                     OCR 抖动不掩盖卡死；读不出值不误报
"""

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
             'checks': {'state': {'on': True, 'expect': '投入', 'debounce': 2}}},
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

        # 造过期日志 / 过期截图 / 无关文件，验证只删该删的
        old_log = os.path.join(st.log_dir, 'AGC-2020-01-01.log')
        with open(old_log, 'w', encoding='utf-8') as f:
            f.write('x\n')
        shot_dir = st.snap_dir
        os.makedirs(shot_dir, exist_ok=True)
        old_shot = os.path.join(shot_dir, '20200101_000000_t1.jpg')
        new_shot = os.path.join(shot_dir, '29990101_000000_t1.jpg')
        keep_file = os.path.join(shot_dir, 'readme.txt')
        for p in (old_shot, new_shot, keep_file):
            with open(p, 'wb') as f:
                f.write(b'x')
        past = _time.mktime((2020, 1, 1, 0, 0, 0, 0, 0, -1))
        os.utime(old_shot, (past, past))

        n_log, n_shot = st.prune()
        tail = st.tail(2)
        ok = (n_lines == 3
              and not os.path.exists(old_log)
              and not os.path.exists(old_shot)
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
                                            'ref_threshold': 0.25, 'debounce': 2}}}],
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

        # 参考图被删：按现场要求要按严重告警处理，不能只写一条警告就安静过去
        os.remove(ref)
        m3 = Monitor(cfg)
        res3 = m3.step(frame('normal'), 0)
        st3 = res3['tasks']['r']['checks']['state']
        alarm3 = [e for e in res3['events'] if e['level'] == '严重']

        ok = (not noise_alarms and matched >= 30
              and first is not None and 205 <= first <= 220
              and diff_states >= 28 and bool(rec)
              and st3['state'] == '未配置' and st3['healthy'] is False
              and bool(alarm3))
        print('%-22s 曝光/平移误报=%d 一致帧=%d 首报=%s 偏离帧=%d 恢复=%s '
              '删图后=%s/%s  %s'
              % ('15 参考图比对', len(noise_alarms), matched,
                 ('%.0fs' % first) if first else '-', diff_states,
                 '有' if rec else '无', st3['state'],
                 '有告警' if alarm3 else '无告警', 'PASS' if ok else 'FAIL'))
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
                             'debounce': 2}})],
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
        return {'timing': {'T_s': 5, 'D_default': D, 'state_every': 0,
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
    raw_cfg = {'timing': {'T_s': 60}}
    normalize_timing(raw_cfg)
    ok_norm = (raw_cfg['timing']['T_s'] == 59
               and bool(raw_cfg['timing'].get('T_s_note')))

    # 4) 状态认不出 / 没上传参考图，都要发严重告警
    gray = np.full((120, 320, 3), 90, np.uint8)
    m3 = Monitor(cfg_for(make_task('u', '远方压板', [0, 0, 1, 1],
                                   {KIND_STATE: {'on': True, 'mode': 'color',
                                                 'expect': '投入',
                                                 'debounce': 1}}, cooldown=0)))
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
                                                 'debounce': 1}}, cooldown=0)))
    ev4 = []
    for t in range(0, 31, 5):
        ev4.extend(m4.step(green, float(t))['events'])
    ok_absent = any(e['level'] == '严重' and '未配置' in e.get('text', '') for e in ev4)

    ok = (ok_flat and ok_block and ok_period and ok_norm
          and ok_unknown and ok_absent)
    print('%-22s 静态报警=%ss 遮挡不误报=%s 混叠自动规避=%s/%s '
          '不确定告警=%s 缺图告警=%s  %s'
          % ('18 静态屏与时间轴', first_ts, '是' if ok_block else '否',
             '是' if ok_period else '否', '是' if ok_norm else '否',
             '是' if ok_unknown else '否', '是' if ok_absent else '否',
             'PASS' if ok else 'FAIL'))
    return ok


def suite_stamp():
    """指令时间判据：OCR 抽值 -> 跨采样比对 -> 判定成立即报警。

    这一项要守住三件事：
      1. 值在变时绝不能报"指令未下发"（把活着的画面判成死的，比漏报更糟）；
      2. 值停住时必须报，且首报时间回溯到"最后变化 + D"，不多加一个采样周期；
      3. OCR 单点抖动不能掩盖卡死，也不能凭空制造卡死。

    用假的 OCR 注入，不依赖系统识别引擎，所以离线也能跑。
    """
    from ..config import KIND_STAMP, make_task
    from ..runner import Monitor
    from ..vision.stamp import (ST_OK, ST_STUCK, ST_UNREAD, StampJudge,
                                canonical_time, extract_values, pick_value)

    # --- 抽值层 ---
    ok_time = extract_values('下发 15:03:22 已执行', 'time') == ['15:03:22']
    ok_shaped = canonical_time('15：O3：22') == '15:03:22'   # 形近字还原
    # Windows OCR 在等宽字体上会把 "0" 认成带斜杠的 ø（实测遇到）。
    # 不还原的后果不只是"这一位错了"：ø 不是数字，整串时刻匹配不上
    # 时刻正则，只捞得到末尾 "3:22"，值被截断、比对结论就失真了。
    ok_slash_zero = canonical_time('15：ø3：22') == '15:03:22'
    # 量程过滤：Windows OCR 把 "0" 认成 "9" 时会读出 "15:93:22"，
    # 分钟 93 不是钟点。这种假值必须挡掉，否则它混进比对会搅乱两个结论：
    # 既可能把"值在变"当成噪声（卡死报不出来），
    # 也可能把噪声当成变化（静默起点一直被重置）。
    # 这里验的是"过滤"这一层（repair=False），修复那一层见 4d。
    ok_range = (extract_values('15:93:22', 'time', repair=False) == []
                and extract_values('15:03:22 15:99:01', 'time',
                                   repair=False) == ['15:03:22']
                and extract_values('25:03:22', 'time', repair=False) == []
                and extract_values('15:03:60', 'time', repair=False) == [])
    ok_num = extract_values('有功 12.5 MW', 'number') == ['12.5']
    ok_pick = extract_values('15:03:10 15:03:22', 'time')[-1] == '15:03:22'
    # 取值规则本身：时刻取"最晚的一个"，与它在列表里的排法无关。
    ok_pickmax = (pick_value(extract_values('15:03:10 15:03:22', 'time')) == '15:03:22'
                  and pick_value(extract_values('15:03:22 15:03:10', 'time')) == '15:03:22')
    ok_custom = extract_values('ID-20260901-XYZ', 'custom',
                               r'[A-Z]{2}-\d{8}-[A-Z]{3}') == ['ID-20260901-XYZ']
    ok_extract = (ok_time and ok_shaped and ok_slash_zero and ok_range
                  and ok_num and ok_pick and ok_pickmax and ok_custom)

    class FakeOCR(object):
        """按帧序列返回文本；用完重复最后一个。"""

        def __init__(self, seq):
            self.seq = list(seq)
            self.i = 0

        def __call__(self, roi):
            t = self.seq[min(self.i, len(self.seq) - 1)]
            self.i += 1
            return t

    def play(seq, D=30, samples=2, T_s=5, tol=0):
        j = StampJudge('指令时间', D=D, samples=samples, tolerance=tol,
                       ocr=FakeOCR(seq))
        j.set_interval(T_s)
        img = np.zeros((10, 10, 3), np.uint8)
        alarms, states = [], []
        t = 0.0
        for _ in seq:
            r = j.update(img, t)
            states.append(r['state'])
            if r['alarm']:
                alarms.append((t, r['trigger_t']))
            t += T_s
        return alarms, states

    # 1) 时标一直在跳 -> 绝不报警。
    #    这一条特别关键：15:03:22 与 15:03:23 的相似度有 0.875，
    #    若用相似度当判据会被当成"同一个值"，活着的画面反而被判成卡死。
    al_live, st_live = play(['15:03:%02d' % (i % 60) for i in range(40)])
    ok_live = not al_live and st_live[-1] == ST_OK

    # 2) 值停住 -> 到 D 报警，首报时间回溯到"最后变化 + D"。
    seq = ['15:03:%02d' % (i % 60) for i in range(20)] + ['15:03:19'] * 30
    al_stuck, st_stuck = play(seq, D=30, samples=2)
    trig = al_stuck[0][1] if al_stuck else None
    ok_stuck = (len(al_stuck) == 1 and trig is not None
                and 120 <= trig <= 130)

    # 3) 卡死期间单点抖动 -> 判定不变，仍报在同一个时刻。
    seq_jit = ['15:03:%02d' % (i % 60) for i in range(20)] + ['15:03:19'] * 40
    seq_jit[24] = '15:03:99'          # 抖动一次，下一拍又读回原值
    al_jit, _ = play(seq_jit, D=30, samples=2)
    ok_jit = len(al_jit) == 1 and 120 <= al_jit[0][1] <= 130

    # 4) 读不出值 -> 不误报卡死（画面问题交给遮挡/设备判据）
    al_unread, st_unread = play([''] * 40, D=30)
    ok_unread = not al_unread and ST_UNREAD in st_unread

    # 4b) 时刻字段不吃字符容错。
    #     钟表每秒钟都在走，"15:03:22 变成 15:03:23" 只差一个字符；
    #     若允许错 1 位，这一格之差会被当成"没变"，
    #     活着的画面反倒被判成"指令未下发"。实测容错=1 时误报 4 次。
    al_tol1, _ = play(['15:03:%02d' % (i % 60) for i in range(40)],
                      D=30, tol=1)
    al_tol2, _ = play(['15:03:%02d' % (i % 60) for i in range(40)],
                      D=30, tol=2)
    ok_tol = not al_tol1 and not al_tol2

    # 4c) 取时刻时取"最晚的一个"，而不是"最后一个"。
    #     指令列表若新指令在上、旧的在下，取最后一个会一直读到最老那条，
    #     它长时间不变 -> 活着的画面被判成指令停发。
    #     这里让"新指令"每 5 秒往前推一格、旧指令固定不动：
    #       取最晚 -> 读到新指令，值一直在变，不报警；
    #       取最后 -> 读到旧指令，值永远不变，D 到点就误报卡死。
    old = '15:02:00'
    seq_order = ['15:03:%02d %s' % (i % 60, old) for i in range(40)]
    al_order, st_order = play(seq_order, D=30)
    ok_order = not al_order and st_order[-1] == ST_OK

    # 4d) 量程修复：OCR 把带斜杠的 0 认成 9，读出 "15:93:22" 这种假钟点。
    #     错一个字 -> 修回来；错两个字段以上（如 "99:99:99"）-> 不修，丢掉不算值，
    #     因为那多半不是"时刻读错"，而是压根没读到时刻，硬修等于凭空造值。
    ok_fix = (extract_values('15:93:22', 'time') == ['15:03:22']
              and extract_values('99:99:99', 'time') == []
              and extract_values('15:99:99', 'time') == [])
    # 量程内的值绝不能被改动
    ok_keep = extract_values('15:03:22', 'time') == ['15:03:22']

    # 5) 整条流水线（Monitor + 事件）：报警级别、任务隔离、首报时间
    cfg = {
        'timing': {'T_s': 5, 'D_default': 120, 'stamp_every': 0},
        'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
        'notify': {'cooldown': 0}, 'source': {'type': 'usb'},
        'tasks': [make_task('st', '指令下发时间', [0, 0, 1, 1],
                            {KIND_STAMP: {'on': True, 'field': 'time',
                                          'D': 30, 'samples': 2}}, cooldown=0)],
    }
    mon = Monitor(cfg)
    # 判据内部走真 OCR，这里换成注入：直接替换 judge 的 _ocr
    mon.tasks[0].judges[KIND_STAMP]._ocr = FakeOCR(
        ['15:03:%02d' % (i % 60) for i in range(20)] + ['15:03:19'] * 30)
    events = []
    t = 0.0
    for _ in range(50):
        events.extend(mon.step(np.zeros((10, 10, 3), np.uint8), t)['events'])
        t += 5
    severe = [e for e in events if e['level'] == '严重']
    ok_pipeline = (len(severe) == 1 and 120 <= severe[0]['ts'] <= 130
                   and severe[0].get('check') == KIND_STAMP)

    ok = (ok_extract and ok_live and ok_stuck and ok_jit and ok_unread
          and ok_tol and ok_order and ok_fix and ok_keep and ok_pipeline)
    print('%-22s 抽值=%s 值在变不误报=%s 卡死=%s 抖动不掩盖=%s '
          '读不出不误报=%s 容错无效=%s 排序无关=%s 量程修复=%s 流水线=%s  %s'
          % ('19 指令时间判据', '通过' if ok_extract else '失败',
             '是' if ok_live else '否',
             ('%.0fs' % trig) if trig else '未报',
             '是' if ok_jit else '否', '是' if ok_unread else '否',
             '是' if ok_tol else '否', '是' if ok_order else '否',
             '是' if (ok_fix and ok_keep) else '否',
             ('%.0fs' % severe[0]['ts']) if severe else '未报',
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
    all_ok &= suite_ocr()
    all_ok &= suite_slowbeat()
    all_ok &= suite_static_and_timing()
    all_ok &= suite_stamp()

    print('-' * 110)
    ms = bench(FreezeJudge('bench', T_s=T_s, D=D), screen)
    print('单次判据耗时 %.2f ms（要求 < 100 ms）%s'
          % (ms, 'PASS' if ms < 100 else 'FAIL'))

    print('-' * 110)
    print('总体：%s' % ('全部通过' if all_ok else '存在失败项'))
    return 0 if all_ok else 1


if __name__ == '__main__':
    sys.exit(main())
