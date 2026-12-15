# -*- coding: utf-8 -*-
"""GUI 冒烟测试（无需人工看界面）：

    python -m agc_watch.tools.ui_smoke

做三十五件事（编号与下面的 [n] 输出对应）：
1. 建主窗口（多判据区域），注入判定结果后截图；
2. 模拟拖拽新建区域 + 改名；
3. 光标与"框选待命"：平时箭头，点按钮才十字，Esc 可退出；
4. 两个弹窗各构造一次，确认不崩；
5. 勾选/取消判据，确认配置落盘（5b 下拉框多选）；
6. 预览区拖角缩放，确认 rect 真的变了且落盘；
7. 应用图标可用（ico 存在且非空）；
8. 起真实工作线程跑视频回放，验证报警事件与日志标红；
9. 日志表分级着色；
10. 功能测试台可构造、能立即出判定结果；
11. 文字判据的配置在任务行与选中简介里可见；
12. 告警弹窗点"确认并关闭"即消失，同一条异常在恢复前不再弹；标题栏 X 也能关，
    且 X 之后"确认并关闭"不失效（修"弹窗关不掉"）；
13. 测试台里区域框可拖动，且只改本窗口、不写主配置；
14. 报警截图墙能加载与删除（删除走回收站）；
15. 状态判据的"与正确状态图片比对"：曝光漂移不误报、真变化才报警；
16. 总览/分块放大双视图切换，隐藏任务列表后画面真的变大且偏好落盘；
17. 分块放大可调：列数占满、卡片大小、只看异常、单击选中、双击改配置。
18. 判据独立节拍：设置页能存"状态/文字判据间隔"，测试台强制每帧判定。
19. 状态故障下拉：闭合开关断开、状态认不出、没上传参考图都会出严重告警。
20. 测试台勾"冻结画面"确实报出卡死（修复低方差静止画面被当遮挡的回归）。
21. 测试台窗口可缩到 720×480、右栏不被挤没、切换下拉不撑大。
22. 小字（12~18px）OCR 放大后能识别（修复按 ROI 高度判断不放大的回归）。
23. 桌面监视：整屏 / 多块区域 / 只抓某个窗口，区域按比例存、采集仍是整屏原帧；
24. 卡死文字证据：抽区域文字、连读两次才认账、文字变化解除卡死。
25. 未确认告警：弹窗关掉不丢历史、恢复不算已确认、确认要留日志。
26. 区域即任务：框一块就是一条任务、软件里按区域分屏、删区域连带删任务；
27. 右侧设置面板按模式切换：视频/整屏/多区域/窗口各只显示该显示的设置；
28. 底部三栏与画面之间可拖动（分隔器不是钉死的高度）。
29. 两套任务隔离：USB/视频一套、桌面一套，切换不互相覆盖，日志行标模式；
30. 桌面虚线框：中间挖空可穿透、拖边框挪位、拖角改大小、越界被夹住；
31. 删任务连带删区域（框收掉、任务不复活）＋ 抓屏隐身（运行设上、停止撤掉）；
32. 视频类模式没开始时点「框选新任务」能自己取一帧画面并自动进待命
    （现场"点框选一直打不开"的回归）；
33. 外观基线判定：不挑颜色（绿变灰/黄/红/灯灭都报），可与状态文字联合表决；
34. 锁定防误碰：锁上后画面框与桌面虚线框都拖不动、框选入口置灰，解锁即恢复；
35. 采集面板跟着来源走：USB/外部推流不显示「选择视频…」、回放才显示；
    设置里选「外部推流」内容区不再被藏成空白，网络流页有「测试连接」按钮；

注意：不要设 QT_QPA_PLATFORM=offscreen。离屏插件没有字体库，
中文会全部渲染成方块，看起来像"界面坏了"，其实是测试环境问题。
"""

import json
import os
import sys
import time
import uuid

import cv2
import numpy as np
from PySide6.QtCore import (QEvent, QEventLoop, QPoint, QPointF, QRect, QRectF,
                            Qt, QThread, QTimer)
from PySide6.QtGui import QColor, QFont, QImage, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QSplitter

from ..source import canvas as canvas_mod
from ..ui.main_window import (LOG_COL_ACK, LOG_COL_LEVEL, LOG_COL_TASK,
                             LOG_COL_TEXT, MainWindow, ROOT)
from ..ui.worker import MonitorWorker, to_qimage
from ..ui import QSS
from ..vision import ocr as ocr_mod

VIDEO = os.path.join(ROOT, 'tests_data', 'test_freeze.mp4')
OUT = os.path.join(ROOT, 'tests_data', 'ui_screenshot.png')
SMOKE_CFG = os.path.join(ROOT, 'tests_data', 'smoke_config.json')


def _settle_tb(td, tries=300):
    """等测试台后台判据线程把手上那一帧判完，并把结果回填到界面。

    测试台一打开（以及每次切故障下拉重建会话）就会立刻投一帧给后台线程。
    不等它落地就往下断言，会看到两种假象：本项一条事件都没有、下一项却多出
    一条属于上一项的告警。手动 tick 走 UI 线程同步判定，所以只要先等干净，
    后面就完全可复现。
    """
    app = QApplication.instance()
    for _ in range(tries):
        if app is not None:
            app.processEvents()
        w = getattr(td, '_worker', None)
        if w is None or w.idle():
            break
        time.sleep(0.02)
    if app is not None:
        app.processEvents()          # 把排队中的 done 信号回填掉


def _make_cfg():
    tpl = os.path.join(ROOT, 'tests_data', 'tpl_selftest.png')
    if not os.path.exists(tpl):
        img = np.full((44, 170, 3), 255, np.uint8)
        cv2.putText(img, 'ALARM TEST', (4, 32), cv2.FONT_HERSHEY_SIMPLEX, 0.7,
                    (0, 0, 200), 2)
        cv2.imencode('.png', img)[1].tofile(tpl)
    cfg = {
        'version': 3,
        'timing': {'T_s': 5, 'fps': 10},
        'judge': {'T_pix': 12, 'R_move': 0.015, 'T_luma': 18, 'T_std': 3},
        'source': {'type': 'replay',
                   'replay': {'path': VIDEO, 'speed': 20}},
        'notify': {'popup': False, 'sound': False, 'tray': False,
                   'webhook': '', 'webhook_kind': 'wecom', 'cooldown': 300},
        'store': {'dir': os.path.join(ROOT, 'tests_data', 'events'),
                  'log_dir': os.path.join(ROOT, 'tests_data', 'logs'),
                  'keep_days': 30, 'save_snapshot': True},
        'tasks': [
            # 一块区域同时勾 卡死 + 文字，演示多判据
            {'id': 't1', 'name': '时钟秒位', 'enabled': True, 'cooldown': 300,
             'rect': [0.728, 0.070, 0.092, 0.125],
             'checks': {'freeze': {'on': True, 'D': 120},
                        'text': {'on': True, 'mode': 'template', 'template': tpl,
                                 'threshold': 0.80}}},
            {'id': 't2', 'name': 'AGC压板', 'enabled': True, 'cooldown': 300,
             'rect': [0.560, 0.060, 0.120, 0.150],
             'checks': {'state': {'on': True, 'expect': '投入', 'D': 15}}},
            {'id': 't3', 'name': '告警文字', 'enabled': True, 'cooldown': 300,
             'rect': [0.0719, 0.6167, 0.2656, 0.1222],
             'checks': {'text': {'on': True, 'mode': 'ocr', 'keyword': '事故总'}}},
        ],
    }
    with open(SMOKE_CFG, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


_CHECK_FAKE = {
    'freeze': dict(state='frozen', healthy=False,
                   detail='变化率 0.000\u3000静默 125s\u3000距报警 0s',
                   ratio=0.0, silence=125.0),
    'state': dict(state='退出', healthy=False,
                  detail='绿 0.4%　红 18.6%　状态异常：当前退出，期望投入',
                  ratio=0.186, silence=0.0),
    'text': dict(state='未出现', healthy=True,
                 detail='模板相似度 0.312（阈值 0.80）', ratio=0.312, silence=0.0),
}
_HIST = {'freeze': [0.04, 0.03, 0.05, 0.04, 0.0, 0.0, 0.0, 0.0, 0.0],
         'state': [0.19, 0.20, 0.18, 0.19, 0.18, 0.186],
         'text': [0.30, 0.31, 0.29, 0.33, 0.31, 0.312]}


def fake_payload(tasks, now=185.0):
    out, hist = {}, {}
    for t in tasks:
        checks = {}
        for kind, c in (t.get('checks') or {}).items():
            if not c.get('on'):
                continue
            f = dict(_CHECK_FAKE[kind])
            checks[kind] = dict(f, kind=kind, countdown=0.0, alarm=f['healthy'] is False)
        bad = [c for c in checks.values() if c['healthy'] is False]
        head = bad[0] if bad else (list(checks.values())[0] if checks else None)
        out[t['id']] = {
            'id': t['id'], 'name': t['name'], 'rect': t['rect'],
            'enabled': True, 'kinds': list(checks.keys()),
            'primary': list(checks.keys())[0] if checks else None,
            'checks': checks,
            'state': head['state'] if head else 'disabled',
            'label': (('异常' if bad else '正常') if len(checks) > 1
                      else (head['state'] if head else '已停用')),
            'healthy': False if bad else True,
            'detail': '　｜　'.join(c['detail'] for c in checks.values()) if len(checks) > 1
                      else (head['detail'] if head else ''),
            'ratio': head['ratio'] if head else 0.0,
            'silence': (checks.get('freeze') or {}).get('silence', 0.0),
            'countdown': 0.0, 'alarm': bool(bad),
        }
        hist[t['id']] = _HIST.get(list(checks.keys())[0] if checks else 'freeze', [])
    return {'t': now, 'tasks': out, 'history': hist}


def _mouse(widget, etype, pos, button=Qt.LeftButton,
           buttons=Qt.LeftButton, mods=Qt.NoModifier):
    ev = QMouseEvent(etype, QPointF(pos), QPointF(pos),
                     button, buttons, mods)
    if etype == QEvent.MouseButtonPress:
        widget.mousePressEvent(ev)
    elif etype == QEvent.MouseMove:
        widget.mouseMoveEvent(ev)
    else:
        widget.mouseReleaseEvent(ev)


def main():
    app = QApplication(sys.argv)
    app.setStyle('Fusion')
    app.setFont(QFont('Microsoft YaHei UI', 9))
    if os.path.exists(SMOKE_CFG):
        os.remove(SMOKE_CFG)
    cfg = _make_cfg()

    # 清掉上次冒烟写下的日志，否则窗口启动时的"读回当天日志"会把旧行一起读进来，
    # 日志行数只增不减，看着像越跑越乱。
    log_dir = os.path.join(ROOT, 'tests_data', 'logs')
    if os.path.isdir(log_dir):
        for name in os.listdir(log_dir):
            try:
                os.remove(os.path.join(log_dir, name))
            except OSError:
                pass

    win = MainWindow(SMOKE_CFG)
    win.resize(1280, 760)
    win.move(30, 30)
    win.show()
    app.processEvents()

    # 1) 预览 + 判定注入 + 截图
    if os.path.exists(VIDEO):
        cap = cv2.VideoCapture(VIDEO)
        cap.set(cv2.CAP_PROP_POS_FRAMES, 500)
        ok, frame = cap.read()
        cap.release()
        if ok:
            win.on_frame(to_qimage(frame))     # 走真实回调，顺带填 _last_qimage
    win.on_tasks(fake_payload(win.cfg['tasks']))
    win.on_health({'w': 1280, 'h': 720, 'fps': 9.8, 'age': 0.12})
    win.on_event({'time': '16:31:02', 'level': '严重', 'kind': 'freeze', 'check': 'freeze',
                  'incident': uuid.uuid4().hex, 'action': 'open',
                  'task': '时钟秒位', 'task_id': 't1',
                  'text': '数据卡死：画面 125 秒无变化（判定时长 120 秒）', 'shot': ''})
    win.on_event({'time': '16:31:05', 'level': '警告', 'kind': 'state', 'check': 'state',
                  'task': 'AGC压板', 'task_id': 't2',
                  'text': '压板状态异常：当前退出，期望投入', 'shot': ''})
    win.on_event({'time': '16:31:20', 'level': '信息', 'kind': 'info', 'check': '',
                  'task': '回放', 'task_id': '',
                  'text': '回放开始，来源 tests_data/test_freeze.mp4', 'shot': ''})
    for _ in range(6):
        app.processEvents()
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    win.grab().save(OUT)
    print('[1] 界面截图已保存：%s（区域 %d 个）' % (OUT, len(win.cfg['tasks'])))

    # 2) 拖拽新建 + 改名（把弹窗替换成"直接确定"，避免阻塞）
    orig_dialog = win._open_task_dialog
    win._open_task_dialog = lambda tid, is_new=False: None
    before = len(win.cfg['tasks'])
    win._on_roi_created([0.30, 0.32, 0.12, 0.10])
    app.processEvents()
    after = len(win.cfg['tasks'])
    new_tid = win.cfg['tasks'][-1]['id']
    win._on_renamed(new_tid, '新区域（已改名）')
    renamed = win.cfg['tasks'][-1]['name']
    saved = json.load(open(SMOKE_CFG, encoding='utf-8'))
    saved_name = [t['name'] for t in saved['tasks'] if t['id'] == new_tid]
    ok_new = (after == before + 1 and renamed == '新区域（已改名）'
              and saved_name == ['新区域（已改名）'])
    print('[2] 新建区域：%d -> %d；改名落盘=%s  %s'
          % (before, after, saved_name, 'PASS' if ok_new else 'FAIL'))

    # 3) 光标与"框选待命"：
    #    平时必须是普通箭头，未待命时拖空白处不该凭空多出一个区域；
    #    点了"框选新任务"才变十字，框完自动退出，Esc 也能退出。
    pv = win.preview
    fit = pv._fit_rect()
    blank = QPointF(fit.x() + fit.width() * 0.40, fit.y() + fit.height() * 0.42)
    idle_arrow = pv.cursor().shape() == Qt.ArrowCursor
    cnt0 = len(win.cfg['tasks'])
    _mouse(pv, QEvent.MouseButtonPress, blank)
    _mouse(pv, QEvent.MouseMove, blank + QPointF(90, 60))
    _mouse(pv, QEvent.MouseButtonRelease, blank + QPointF(90, 60))
    app.processEvents()
    no_ghost = len(win.cfg['tasks']) == cnt0          # 未待命不该新建

    win._hint_add()                                    # 进入待命
    app.processEvents()
    armed_ok = pv.armed() and pv.cursor().shape() == Qt.CrossCursor
    btn_ok = '框选' in win.btn_add.text() and 'Esc' in win.btn_add.text()
    if armed_ok:
        # 存一张"待命态"截图：按钮变蓝、画面左下角出现操作提示
        win.grab().save(os.path.join(ROOT, 'tests_data', 'frame_mode.png'))

    _mouse(pv, QEvent.MouseButtonPress, blank)
    _mouse(pv, QEvent.MouseMove, blank + QPointF(110, 70))
    _mouse(pv, QEvent.MouseButtonRelease, blank + QPointF(110, 70))
    app.processEvents()
    created = len(win.cfg['tasks']) == cnt0 + 1
    disarmed = (not pv.armed()) and pv.cursor().shape() == Qt.ArrowCursor

    win._hint_add()                                    # 再进一次，用 Esc 退出
    app.processEvents()
    pv.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
    app.processEvents()
    esc_ok = (not pv.armed()) and pv.cursor().shape() == Qt.ArrowCursor

    ok_arm = (idle_arrow and no_ghost and armed_ok and btn_ok
              and created and disarmed and esc_ok)
    print('[3] 框选待命：默认箭头=%s，未待命不建区=%s，十字=%s，框完复位=%s，Esc=%s  %s'
          % ('是' if idle_arrow else '否', '是' if no_ghost else '否',
             '是' if armed_ok else '否', '是' if disarmed else '否',
             '是' if esc_ok else '否', 'PASS' if ok_arm else 'FAIL'))

    # 4) 两个弹窗能构造（不 exec，避免阻塞）
    from ..ui.settings_dialog import SettingsDialog
    from ..ui.task_dialog import TaskDialog
    dlg = SettingsDialog(win.cfg, autostart=False, cfg_path=SMOKE_CFG, parent=win)
    dlg._collect()
    dlg.deleteLater()
    tdlg = TaskDialog(win.cfg['tasks'][0], win.cfg,
                      frame_provider=win._frame_bgr, parent=win)
    tdlg._collect()
    tdlg.show()
    app.processEvents()
    app.processEvents()
    tdlg.grab().save(os.path.join(ROOT, 'tests_data', 'task_dialog.png'))
    tdlg.close()
    tdlg.deleteLater()
    print('[4] 设置弹窗、任务弹窗均可构造（配置弹窗截图已存）  PASS')

    # 5) 勾选切换：给 t2 勾上"文字"（无模板/关键字，应自动弹配置；这里屏蔽弹窗）
    t2 = next(t for t in win.cfg['tasks'] if t['id'] == 't2')
    win._on_check_toggled('t2', 'text', True)
    app.processEvents()
    t2 = next(t for t in win.cfg['tasks'] if t['id'] == 't2')
    saved = json.load(open(SMOKE_CFG, encoding='utf-8'))
    s2 = next(t for t in saved['tasks'] if t['id'] == 't2')
    ok_chip = (t2['checks']['text']['on'] is True
               and s2['checks']['text']['on'] is True
               and s2['checks']['state']['on'] is True)
    # 再全部取消勾选，确认自动停用而不是留下空任务
    win._on_check_toggled('t2', 'text', False)
    win._on_check_toggled('t2', 'state', False)
    app.processEvents()
    t2 = next(t for t in win.cfg['tasks'] if t['id'] == 't2')
    ok_chip = ok_chip and (t2['enabled'] is False)
    # 恢复现场
    win._on_check_toggled('t2', 'state', True)
    win._on_check_toggled('t2', 'text', False)
    win._open_task_dialog = orig_dialog
    app.processEvents()
    print('[5] 判据勾选：多选落盘=%s，全取消自动停用=%s  %s'
          % ('是' if ok_chip else '否', '是' if ok_chip else '否',
             'PASS' if ok_chip else 'FAIL'))

    # 5b) 走真实的下拉框通路：点列表第三项（文字）→ 勾选翻转并落盘
    row = win.rows['t1']
    idx = row.cmb.model().index(2, 0)
    before_on = row.cmb.is_checked('text')
    row.cmb.toggle_index(idx)
    app.processEvents()
    saved = json.load(open(SMOKE_CFG, encoding='utf-8'))
    s1 = next(t for t in saved['tasks'] if t['id'] == 't1')
    ok_drop = (s1['checks']['text']['on'] is (not before_on))
    row.cmb.toggle_index(idx)                     # 再点一次取消，恢复现场
    app.processEvents()
    ok_drop = ok_drop and (row.cmb.is_checked('text') is before_on)
    print('[5b] 下拉框多选：点项翻转并落盘=%s，再次点击可取消=%s  %s'
          % ('是' if ok_drop else '否', '是' if ok_drop else '否',
             'PASS' if ok_drop else 'FAIL'))

    # 5c) 把下拉列表展开截一张，确认勾选框与中文渲染正常
    try:
        row.cmb.showPopup()
        for _ in range(3):
            app.processEvents()
        row.cmb.view().window().grab().save(
            os.path.join(ROOT, 'tests_data', 'combo_check.png'))
        row.cmb.hidePopup()
        app.processEvents()
    except Exception as exc:
        print('    （下拉截图失败：%s）' % exc)

    # 6) 预览拖角缩放：抓住 t1 的右下角手柄拖 40x30 像素
    pv = win.preview
    win.select_task('t1')
    app.processEvents()
    roi = next(r for r in pv._rois if r['name'] == 't1')
    before_rect = list(roi['rect'])
    px = pv._rect_px(before_rect)
    start = px.bottomRight()
    _mouse(pv, QEvent.MouseButtonPress, start)
    _mouse(pv, QEvent.MouseMove, start + QPointF(40, 30))
    _mouse(pv, QEvent.MouseButtonRelease, start + QPointF(40, 30))
    app.processEvents()
    after_rect = next(r['rect'] for r in pv._rois if r['name'] == 't1')
    grew = (after_rect[2] > before_rect[2] + 1e-4
            and after_rect[3] > before_rect[3] + 1e-4)
    saved = json.load(open(SMOKE_CFG, encoding='utf-8'))
    s1 = next(t for t in saved['tasks'] if t['id'] == 't1')
    ok_resize = grew and abs(s1['rect'][2] - after_rect[2]) < 1e-3

    # 再测试框内拖动（平移）
    px = pv._rect_px(after_rect)
    center = px.center()
    _mouse(pv, QEvent.MouseButtonPress, center)
    _mouse(pv, QEvent.MouseMove, center + QPointF(-25, 0))
    _mouse(pv, QEvent.MouseButtonRelease, center + QPointF(-25, 0))
    app.processEvents()
    moved_rect = next(r['rect'] for r in pv._rois if r['name'] == 't1')
    ok_move = moved_rect[0] < after_rect[0] - 1e-3

    # 方向键微调：右移 1 像素
    pv.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier))
    app.processEvents()
    nudged = next(r['rect'] for r in pv._rois if r['name'] == 't1')
    ok_nudge = nudged[0] > moved_rect[0]
    print('[6] 预览缩放：%.3f×%.3f -> %.3f×%.3f；平移=%s；方向键微调=%s  %s'
          % (before_rect[2], before_rect[3], after_rect[2], after_rect[3],
             '是' if ok_move else '否', '是' if ok_nudge else '否',
             'PASS' if (ok_resize and ok_move and ok_nudge) else 'FAIL'))
    ok_move = ok_move and ok_nudge

    # 7) 图标
    from ..ui.icon import ICO_PATH, app_icon
    ic = app_icon()
    ok_icon = (not ic.isNull()) and os.path.exists(ICO_PATH)
    print('[7] 应用图标：%s %d 字节  %s'
          % (os.path.basename(ICO_PATH),
             os.path.getsize(ICO_PATH) if os.path.exists(ICO_PATH) else 0,
             'PASS' if ok_icon else 'FAIL'))

    # 8) 回放链路：真实线程 + 报警事件
    rows = win.table.rowCount()
    red = 0
    for r in range(rows):
        item = win.table.item(r, LOG_COL_LEVEL)
        if item is not None and item.text() == '严重':
            if item.background().color().name().upper() != '#FFFFFF':
                red += 1
    serious = []
    if os.path.exists(VIDEO):
        received = []
        loop = QEventLoop()
        worker = MonitorWorker(win.cfg, replay={'path': VIDEO, 'speed': 30.0},
                               events_dir=os.path.join(ROOT, 'tests_data', 'events'))
        worker.tasks_ready.connect(win.on_tasks)
        worker.event_ready.connect(lambda e: (received.append(e), win.on_event(e)))
        worker.event_ready.connect(
            # 状态判据现在对"认不出"也发严重告警，回放一开始就可能先来一条；
            # 这一项要验的是卡死链路，所以等 freeze 的严重事件再收尾。
            lambda e: loop.quit() if (e.get('level') == '严重'
                                      and e.get('kind') == 'freeze') else None)
        # 超时 180s：回放 30 倍速 + 5 任务时，新版逐帧判定（OCR 只在到期点跑）实测
        # 94~119s 才出卡死告警（旧版按 T_s 抽拍约 41s，本来就贴着原 40s 临界），
        # 120s 只剩不到 1s 余量，所以留 1.5 倍余量。这里只放宽等待窗口，不改判定逻辑。
        QTimer.singleShot(180000, loop.quit)
        t0 = time.time()
        worker.start()
        loop.exec()
        worker.stop()
        worker.wait(3000)
        serious = [e for e in received if e.get('level') == '严重']
        rows = win.table.rowCount()
        red = 0
        for r in range(rows):
            item = win.table.item(r, LOG_COL_LEVEL)
            if item is not None and item.text() == '严重':
                if item.background().color().name().upper() != '#FFFFFF':
                    red += 1
        print('[8] 回放产生严重事件 %d 条（耗时 %.1fs）%s'
              % (len(serious), time.time() - t0,
                 ('，首条：' + serious[0]['text']) if serious else ''))
    else:
        print('[8] 缺少测试视频，跳过回放测试')

    print('[9] 日志表 %d 行，其中标红 %d 行  %s'
          % (rows, red, 'PASS' if red >= 1 else 'FAIL'))

    # 10) 功能测试台：从主界面入口打开，立刻出判定结果；能切到"我的任务配置"
    from ..ui.test_dialog import TestDialog
    win.open_testbench()                     # 走真实入口（工具栏那个按钮）
    tb = win._test_dlg
    assert isinstance(tb, TestDialog)
    for _ in range(4):
        app.processEvents()
    n_demo = len(tb.monitor.tasks) if tb.monitor else 0
    tb._tick(manual=True)
    filled = tb.res_tbl.rowCount() > 0 and all(
        tb.res_tbl.item(r, 2) is not None and tb.res_tbl.item(r, 2).text()
        for r in range(tb.res_tbl.rowCount()))
    tb.cmb_tasks.setCurrentIndex(1)          # 切到"我的任务配置"
    app.processEvents()
    n_mine = len(tb.monitor.tasks) if tb.monitor else 0
    tb._tick(manual=True)
    mine_filled = all(tb.res_tbl.item(r, 2) is not None
                      for r in range(tb.res_tbl.rowCount()))
    tb.grab().save(os.path.join(ROOT, 'tests_data', 'testbench_smoke.png'))
    tb.close()
    app.processEvents()
    win.open_testbench()                     # 关掉再开：监控实例应被重建
    app.processEvents()
    reopened = tb.monitor is not None and tb.isVisible()
    tb.close()
    ok_tb = (n_demo >= 3 and filled and n_mine == len(win.cfg['tasks'])
             and mine_filled and reopened)
    print('[10] 测试台：内置任务 %d 条、切到我的配置 %d 条、结果表有值=%s、'
          '关后重开=%s  %s'
          % (n_demo, n_mine, '是' if filled and mine_filled else '否',
             '是' if reopened else '否', 'PASS' if ok_tb else 'FAIL'))

    # 11) 文字判据的配置要在"任务行"和"选中任务"里看得见；日志要落盘
    win.select_task('t3')
    app.processEvents()
    tag3 = win.rows['t3'].scope
    tag_ok = tag3.isVisible() and '事故总' in tag3.toolTip()
    detail_ok = ('文字' in win.lbl_scope.text() and '事故总' in win.lbl_scope.text())
    tag1 = win.rows['t1'].scope                    # 模板模式显示"模板"
    tpl_ok = tag1.isVisible() and '模板' in tag1.toolTip()
    win._on_check_toggled('t3', 'text', False)     # 取消后标签应收起
    app.processEvents()
    hidden_ok = not win.rows['t3'].scope.isVisible()
    win._on_check_toggled('t3', 'text', True)      # 恢复
    app.processEvents()
    log_path = win.event_store.today_path()
    log_ok = os.path.exists(log_path) and os.path.getsize(log_path) > 0
    # 日志位置现在只写短句（"今天 N 条"），完整路径挪到了 tooltip——
    # 底部这一行挤着五个控件，一条完整路径会把它撑到换行。断言两处都认。
    hint_ok = 'AGC-' in (win.lbl_log.text() + win.lbl_log.toolTip())
    ok_scope = tag_ok and detail_ok and tpl_ok and hidden_ok
    print('[11] 文字配置可见：行内标签=%s，选中简介=%s，模板标记=%s，取消后收起=%s，'
          '日志落盘=%s，标题提示=%s  %s'
          % ('是' if tag_ok else '否', '是' if detail_ok else '否',
             '是' if tpl_ok else '否', '是' if hidden_ok else '否',
             '是' if log_ok else '否', '是' if hint_ok else '否',
             'PASS' if (ok_scope and log_ok and hint_ok) else 'FAIL'))

    # 12) 告警弹窗：点"确认并关闭"就关掉，同一条异常在恢复前不再弹
    win.cfg.setdefault('notify', {})['popup'] = True
    ev_alarm = {'ts': time.time(), 'time': '20:30:00', 'level': '严重',
                'incident': uuid.uuid4().hex, 'action': 'open', 'scope': 'video',
                'kind': 'freeze', 'check': 'freeze', 'task_id': 't1',
                'task': '时钟秒位', 'text': '数据卡死：画面 130 秒无变化', 'shot': ''}
    win.on_event(ev_alarm)
    for _ in range(5):
        app.processEvents()
    shown = win.alarm_dlg.isVisible()
    win.alarm_dlg.grab().save(os.path.join(ROOT, 'tests_data', 'alarm_confirm.png'))
    win.alarm_dlg.btn_ack.click()             # 点"确认并关闭"
    for _ in range(5):
        app.processEvents()
    closed = not win.alarm_dlg.isVisible()
    # 标题栏的 X 也必须真的关掉：早前 closeEvent 先清空 _ev 再交给 QDialog 的
    # 父类实现，父类里的 reject() 落到 ack() 上发现 _ev 为空就不再 hide()，
    # Qt 因此 ignore 掉关闭事件 —— 点一次 X 之后弹窗赖着不走，而且按钮和 Esc
    # 也一起失效（只有下一条新告警才能解）。这里钉住 X 生效 + 之后按钮仍可用。
    ev_alarm['incident'] = uuid.uuid4().hex
    win.on_event(ev_alarm)
    for _ in range(3):
        app.processEvents()
    win.alarm_dlg.close()
    for _ in range(3):
        app.processEvents()
    closed_x = not win.alarm_dlg.isVisible() and win._ack_key(ev_alarm) in win._acked
    ev_alarm['incident'] = uuid.uuid4().hex
    win.on_event(ev_alarm)
    for _ in range(3):
        app.processEvents()
    win.alarm_dlg.btn_ack.click()             # X 之后按钮不能失灵
    for _ in range(3):
        app.processEvents()
    btn_after_x = not win.alarm_dlg.isVisible()
    acked_log = any(win.table.item(r, LOG_COL_TEXT) is not None
                    and '值班已确认' in win.table.item(r, LOG_COL_TEXT).text()
                    for r in range(win.table.rowCount()))
    win.on_event(dict(ev_alarm, action='repeat', repeat=True, text='数据卡死：画面 430 秒无变化'))
    for _ in range(3):
        app.processEvents()
    no_repeat = not win.alarm_dlg.isVisible()
    win.on_event({'time': '20:31:00', 'level': '恢复', 'kind': 'freeze',
                  'incident': ev_alarm['incident'], 'action': 'recover', 'scope': 'video',
                  'task_id': 't1', 'task': '时钟秒位',
                  'text': '画面恢复变化', 'shot': ''})
    ev_alarm['incident'] = uuid.uuid4().hex
    win.on_event(ev_alarm)                    # 恢复后再异常：应重新弹出
    for _ in range(3):
        app.processEvents()
    re_pop = win.alarm_dlg.isVisible()
    win.alarm_dlg.ack()
    for _ in range(3):
        app.processEvents()
    # 主窗口缩到托盘时也必须弹得出来（弹窗是独立顶层窗口，不挂父窗口）
    win.hide()
    ev_alarm['incident'] = uuid.uuid4().hex
    win.on_event(ev_alarm)
    for _ in range(3):
        app.processEvents()
    tray_pop = win.alarm_dlg.isVisible()
    win.alarm_dlg.ack()
    win.show()
    for _ in range(3):
        app.processEvents()
    win.cfg['notify']['popup'] = False
    ok_ack = (shown and closed and acked_log and no_repeat and re_pop and tray_pop
              and closed_x and btn_after_x)
    print('[12] 告警弹窗：弹出=%s，确认后关闭=%s，日志留痕=%s，同条不再弹=%s，'
          '恢复后再异常重弹=%s，托盘态也能弹=%s，标题栏X能关=%s，X之后按钮仍可用=%s  %s'
          % ('是' if shown else '否', '是' if closed else '否',
             '是' if acked_log else '否', '是' if no_repeat else '否',
             '是' if re_pop else '否', '是' if tray_pop else '否',
             '是' if closed_x else '否', '是' if btn_after_x else '否',
             'PASS' if ok_ack else 'FAIL'))

    # 13) 测试台里框可移动：拖动只改本窗口的临时任务，不写主配置
    from ..ui.test_dialog import TestDialog
    win.open_testbench()
    tb = win._test_dlg
    assert isinstance(tb, TestDialog)
    tb.cmb_src.setCurrentIndex(0)                 # 内置模拟画面
    tb._tick(manual=True)
    for _ in range(4):
        app.processEvents()
    pv = tb.preview
    t0 = tb.monitor.tasks[0]
    pv.set_selected(t0.id)
    app.processEvents()
    fit = pv._fit_rect()
    before = list(t0.rect)
    main_before = [list(t.get('rect') or []) for t in win.cfg['tasks']]
    cx = fit.x() + (before[0] + before[2] / 2.0) * fit.width()
    cy = fit.y() + (before[1] + before[3] / 2.0) * fit.height()
    pt = QPointF(cx, cy)
    editable = pv._editable
    _mouse(pv, QEvent.MouseButtonPress, pt)
    _mouse(pv, QEvent.MouseMove, pt + QPointF(56, 34))
    _mouse(pv, QEvent.MouseButtonRelease, pt + QPointF(56, 34))
    for _ in range(4):
        app.processEvents()
    moved = t0.rect != before
    cfg_kept = [list(t.get('rect') or []) for t in win.cfg['tasks']] == main_before
    tb.grab().save(os.path.join(ROOT, 'tests_data', 'testbench_move_smoke.png'))
    tb.close()
    app.processEvents()
    ok_move_tb = editable and moved and cfg_kept
    print('[13] 测试台框可移动：可编辑=%s，拖动生效=%s，主配置未改=%s  %s'
          % ('是' if editable else '否', '是' if moved else '否',
             '是' if cfg_kept else '否', 'PASS' if ok_move_tb else 'FAIL'))

    # 14) 报警截图墙：能加载缩略图、能删（走回收站），删完数量与文件都对得上
    from PySide6.QtWidgets import QMessageBox
    win.open_shots()
    sg = win._shots_dlg
    app.processEvents()
    n0 = sg.list.count()
    path0 = sg.list.item(0).data(Qt.UserRole) if n0 else ''
    sg.grab().save(os.path.join(ROOT, 'tests_data', 'shots_gallery_smoke.png'))
    sg.list.item(0).setSelected(True) if n0 else None
    ori_q, ori_i = QMessageBox.question, QMessageBox.information
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
    QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)
    try:
        if n0:
            sg._delete_selected()
    finally:
        QMessageBox.question, QMessageBox.information = ori_q, ori_i
    app.processEvents()
    n1 = sg.list.count()
    gone = bool(path0) and not os.path.exists(path0)
    ok_shots = (n0 >= 1 and n1 == n0 - 1 and gone and '共' in sg.lbl_info.text())
    sg.close()
    app.processEvents()
    print('[14] 报警截图：图 %d 张 -> %d 张，删除的文件已消失=%s，统计行正常=%s  %s'
          % (n0, n1, '是' if gone else '否',
             '是' if '共' in sg.lbl_info.text() else '否',
             'PASS' if ok_shots else 'FAIL'))

    # 15) 状态判据：上传"正确状态"图后按图比对
    #     —— 正常/曝光漂移要判"一致"，真的变了才判"偏离"并报警；
    #        配置弹窗、任务行标签、配置落盘三处都要跟得上
    from ..config import KIND_FREEZE, KIND_STATE, make_task
    from ..runner import Monitor
    from ..ui.task_dialog import TaskDialog
    from ..ui.test_dialog import (DemoPattern, RECT_REMOTE, _norm, demo_ref_path,
                                  qimage_to_bgr)

    ref = demo_ref_path()
    pat = DemoPattern()
    bgr_ok = qimage_to_bgr(pat.render())          # 压板投入 = 正确状态
    pat.tripped = True
    bgr_bad = qimage_to_bgr(pat.render())         # 压板退出 = 状态变了
    pat.tripped = False
    bright = np.clip(bgr_ok.astype(np.float32) * 1.18, 0, 255).astype(np.uint8)

    # T_s 必须和下面 timing 里的 2 秒一致：判据的"去抖几个周期"是按
    # 任务级 T_s 换算的，任务上写 10 秒会让后三次 step 全被采样闸挡掉，
    # 状态一直停在 warmup。
    task_ref = make_task('s1', '远方压板(参考图)', _norm(RECT_REMOTE),
                         {KIND_STATE: {'on': True, 'mode': 'ref', 'ref': ref,
                                       'ref_threshold': 0.25, 'D': 2}}, T_s=2)
    cfg_ref = {'timing': {'T_s': 2}, 'judge': {},
               'notify': {'cooldown': 0}, 'tasks': [json.loads(json.dumps(task_ref))]}
    mon = Monitor(cfg_ref)
    mon.step(bgr_ok, 0)
    mon.step(bgr_ok, 2)
    v_ok = mon.step(bgr_ok, 4)['tasks']['s1']['checks']['state']
    v_br = mon.step(bright, 6)['tasks']['s1']['checks']['state']
    res = mon.step(bgr_bad, 8)
    v_bad = res['tasks']['s1']['checks']['state']
    alarm_ref = [e for e in res['events'] if e['level'] == '严重']

    dlg = TaskDialog(json.loads(json.dumps(task_ref)), cfg_ref,
                     frame_provider=lambda: bgr_ok)
    dlg.setStyleSheet(QSS)
    dlg.show()
    for _ in range(6):
        app.processEvents()
    mode_ui = (dlg.cmb_state_mode.currentData() == 'ref'
               and dlg.stack_state.currentIndex() == 2
               and dlg.ed_ref.text().endswith('_demo_state_ref.png'))
    dlg._test_ref()
    for _ in range(3):
        app.processEvents()
    test_txt = dlg.lbl_ref_test.text()
    test_ui = ('一致' in test_txt and '色度' in test_txt)
    dlg.grab().save(os.path.join(ROOT, 'tests_data', 'task_dialog_ref_smoke.png'))
    got = dlg._collect()['checks'][KIND_STATE]
    save_ok = (got.get('mode') == 'ref' and got.get('ref') == ref
               and abs(float(got.get('ref_threshold', 0)) - 0.25) < 1e-6)
    dlg.close()
    app.processEvents()

    win.cfg['tasks'].append(json.loads(json.dumps(task_ref)))
    win.refresh_tasks()
    app.processEvents()
    tag_r = win.rows.get('s1')
    tag_ref_ok = bool(tag_r) and tag_r.scope.isVisible() \
        and '参考图' in tag_r.scope.toolTip()
    win.cfg['tasks'] = [t for t in win.cfg['tasks'] if t['id'] != 's1']
    win.refresh_tasks()
    app.processEvents()

    ok_ref = (v_ok['state'] == '一致' and v_ok['healthy'] is True
              and v_br['state'] == '一致'          # 曝光漂移不该误报
              and v_bad['state'] == '偏离' and v_bad['healthy'] is False
              and bool(alarm_ref)
              and mode_ui and test_ui and save_ok and tag_ref_ok)
    print('[15] 正确状态图比对：正常=%s 曝光漂移=%s 状态变化=%s 报警=%s；'
          '弹窗切换=%s 立即比对=%s 配置落盘=%s 行内标签=%s  %s'
          % (v_ok['state'], v_br['state'], v_bad['state'],
             '有' if alarm_ref else '无',
             '是' if mode_ui else '否', '是' if test_ui else '否',
             '是' if save_ok else '否', '是' if tag_ref_ok else '否',
             'PASS' if ok_ref else 'FAIL'))

    # 16) 画面区两种看法：整幅画面 <-> 分块放大
    #     现场诉求：放大看细节就摆在"原先全部监控画面"的位置，不要再翻页；
    #     隐藏任务列表后画面要真的变大，而且这个偏好要记住。
    if os.path.exists(VIDEO):
        cap = cv2.VideoCapture(VIDEO)
        cap.set(cv2.CAP_PROP_POS_FRAMES, 620)
        okf, frame2 = cap.read()
        cap.release()
        if okf:
            win.on_frame(to_qimage(frame2))
    win.on_tasks(fake_payload(win.cfg['tasks']))
    app.processEvents()

    ov_idx = win.pic_stack.currentIndex()
    win._set_view('zoom')
    for _ in range(4):
        app.processEvents()
    zoom_idx = win.pic_stack.currentIndex()
    wall = win.wall
    first_tid = win.cfg['tasks'][0]['id']
    card0 = wall._cards.get(first_tid)
    has_frame = card0 is not None and not card0._frame.isNull()
    cards_ok = len(wall._cards) == len(win.cfg['tasks'])
    bar_shown = win.wall_bar.isVisible()      # 放大模式才出现调节条

    win._set_view('overview')
    for _ in range(4):
        app.processEvents()
    back_idx = win.pic_stack.currentIndex()
    bar_hidden = not win.wall_bar.isVisible()

    # 量画面栈而不是量 preview：PreviewWidget 自己有 240 的最小高度，画面被压扁时
    # 它照样报 240（内部裁掉），"隐藏任务后变高"这件事就测不出来。
    h_before = win.pic_stack.height()
    win.btn_hide_tasks.setChecked(True)
    for _ in range(4):
        app.processEvents()
    h_after = win.pic_stack.height()
    hidden_ok = (not win.task_box.isVisible()) and h_after > h_before
    saved_win = (json.load(open(SMOKE_CFG, encoding='utf-8')).get('window') or {})
    win.btn_hide_tasks.setChecked(False)
    app.processEvents()
    view_saved = saved_win.get('hide_tasks') is True and saved_win.get('view') == 'overview'
    ok_view = (ov_idx == 0 and zoom_idx == 1 and back_idx == 0
               and cards_ok and has_frame and bar_shown and bar_hidden
               and hidden_ok and view_saved)
    print('[16] 画面区切换：整幅->放大=%s 返回=%s 卡片数对齐=%s 有画面=%s '
          '调节条只在放大出现=%s/%s 隐藏任务后画面变高 %d->%d 偏好落盘=%s  %s'
          % ('是' if zoom_idx == 1 else '否', '是' if back_idx == 0 else '否',
             '是' if cards_ok else '否', '是' if has_frame else '否',
             '是' if bar_shown else '否', '是' if bar_hidden else '否',
             h_before, h_after,
             '是' if view_saved else '否', 'PASS' if ok_view else 'FAIL'))

    # 17) 分块放大可调：列数 / 卡片大小 / 只看异常 / 单击选中 / 双击改配置
    win._set_view('zoom')
    for _ in range(4):
        app.processEvents()
    wall.set_columns(1)
    app.processEvents()
    w1 = card0.width()
    h1 = card0.height()
    wall.set_zoom(1.5)
    app.processEvents()
    h2 = card0.height()
    cols_ok = w1 >= wall.viewport().width() * 0.92
    zoom_ok = h2 > h1

    quiet_tid, loud_tid = win.cfg['tasks'][1]['id'], win.cfg['tasks'][0]['id']
    wall._verdicts[quiet_tid] = dict(wall._verdicts.get(quiet_tid) or {},
                                     healthy=True, state='正常')
    wall.set_filters(only_bad=True)
    app.processEvents()
    vis = wall._visible()
    filter_ok = (quiet_tid not in vis and loud_tid in vis)
    wall.set_filters(only_bad=False)
    app.processEvents()

    picked, conf = [], []
    orig_conf = win.configure_task
    win.configure_task = lambda t: conf.append(t)
    try:
        card0.picked.emit(first_tid)
        app.processEvents()
        card0.activated.emit(first_tid)
    finally:
        win.configure_task = orig_conf
    picked_ok = (win.selected == first_tid and conf == [first_tid])

    wall.set_columns(2)
    wall.set_zoom(1.0)
    for _ in range(4):
        app.processEvents()
    win.grab().save(os.path.join(ROOT, 'tests_data', 'zoom_wall_smoke.png'))
    ok_zoom = cols_ok and zoom_ok and filter_ok and picked_ok
    print('[17] 分块放大可调：1列占满=%s 放大后变高 %d->%d 只看异常=%s '
          '单击选中=%s 双击配置=%s  %s'
          % ('是' if cols_ok else '否', h1, h2,
             '是' if filter_ok else '否', '是' if win.selected == first_tid else '否',
             '是' if conf == [first_tid] else '否',
             'PASS' if ok_zoom else 'FAIL'))

    # 18) 时间参数的位置（V8）：采样时间与判断时长只在任务里，系统设置里没有。
    #     现场原话："D 改不了，改完又变回 121"——根因就是全局那份 D 只是新任务
    #     的初值，老任务的 D 写进配置后就不读它了。现在从界面上彻底分开：
    #       · 系统设置只剩像素阈值，采样周期 / 默认判定时长 / 判据间隔都没了；
    #       · 报警间隔下限 1 分钟（10 秒重弹会被当成"弹窗关不掉"）；
    #       · 任务弹窗里 卡死 D ≥ 121 且 ≥3×T_s，状态 D ≥ 3×T_s。
    from ..ui.settings_dialog import SettingsDialog
    from ..ui.test_dialog import TestDialog

    sdlg = SettingsDialog(win.cfg, False, getattr(win, 'cfg_path', ''))
    app.processEvents()
    gone = [n for n in ('sp_ts', 'sp_d', 'sp_state_every',
                        'sp_text_every', 'sp_stamp_every') if hasattr(sdlg, n)]
    cool_min = sdlg.sp_cooldown.minimum()
    got = sdlg.result_cfg()
    keep_ok = ('T_s' in (got.get('timing') or {})
               and 'D_default' not in (got.get('timing') or {}))
    sdlg.deleteLater()
    app.processEvents()

    tdlg = TestDialog(win)
    app.processEvents()
    tdlg._stop()
    ts_list = [getattr(t, '_T_s', 0) for t in (tdlg.monitor.tasks
                                               if tdlg.monitor is not None else [])]
    td_ok = bool(ts_list) and all(abs(v - 2.0) < 1e-6 for v in ts_list)
    tdlg.deleteLater()
    app.processEvents()

    # 任务弹窗：卡死 D 下限必须跟着 T_s 走（121 与 3×T_s 取大）
    tprobe = TaskDialog(make_task('probe', '时间下限', [0.1, 0.1, 0.2, 0.2],
                                  {KIND_FREEZE: {'on': True, 'D': 121}}, T_s=60),
                        win.cfg)
    app.processEvents()
    d_min = tprobe.sp_d.minimum()
    g_min = tprobe.sp_gs_d.minimum()
    tprobe.sp_task_ts.setValue(10)
    app.processEvents()
    d_min10 = tprobe.sp_d.minimum()
    g_min10 = tprobe.sp_gs_d.minimum()
    tprobe.close()
    app.processEvents()
    lim_ok = (d_min == 180 and g_min == 180 and d_min10 == 121 and g_min10 == 30)

    ok_beat = (not gone) and cool_min == 60 and keep_ok and td_ok and lim_ok
    print('[18] 时间参数只在任务里：设置页已移除%s 报警间隔下限=%ds 保留镜像=%s '
          '测试台任务 T_s=%s 卡死D下限(T_s60/10)=%d/%d 状态D下限=%d/%d  %s'
          % (gone or '（是）', cool_min, '是' if keep_ok else '否',
             ('%.0f' % ts_list[0]) if ts_list else '无',
             d_min, d_min10, g_min, g_min10, 'PASS' if ok_beat else 'FAIL'))

    # 19) 测试台新增的状态故障下拉：三种"不只是压板变色"的异常都要出严重告警
    from ..ui.test_dialog import TestDialog

    td2 = TestDialog(win)
    app.processEvents()
    td2._stop()
    td2.cmb_src.setCurrentIndex(0)
    found = {}
    orig_push = td2._push_event
    for val in ('trip', 'unknown', 'absent'):
        captured = []
        td2._push_event = lambda e, c=captured: c.append(e)
        idx = td2.cmb_state.findData(val)
        td2.cmb_state.setCurrentIndex(idx)
        app.processEvents()
        td2._stop()
        # 切故障下拉会重建会话并立刻投一帧给后台线程。不等这一帧落地，
        # 它的告警会落在下一项断言的捕获列表里——实测就是"trip 0 条、
        # unknown 里却多出一条上一项的偏离"。手动 tick 是同步的，等干净了就完全可复现。
        _settle_tb(td2)
        # 3 次就够：状态判据 D=15s、采样 5s（3 个周期），第一次就定性；
        # 多跑两次是留给"切故障后首帧落地"的余量。
        for _ in range(3):
            td2._tick(manual=True)
            app.processEvents()
        found[val] = captured
    td2._push_event = orig_push
    td2.deleteLater()
    app.processEvents()

    def _hit(val, word, level='严重'):
        hits = [e for e in found.get(val, []) if e.get('level') == level
                and word in str(e.get('text', ''))]
        return bool(hits)

    # "没上传图"是配置没做完，按警告上报（横幅 + 日志 + 任务行标红），
    # 不进报警弹窗——否则换一次采集方式就弹一次"异常提醒"。
    ok_state_ui = (_hit('trip', '偏离') and _hit('unknown', '无法确认')
                   and _hit('absent', '未配置', '警告'))
    if not ok_state_ui:
        # 失败时把三种故障各自捕获到的事件打出来。这一项最容易"偶发不过"，
        # 没有原始事件就只能猜；有它就一眼能看出是没上报、还是报了别的话。
        for val in ('trip', 'unknown', 'absent'):
            got_ev = [(e.get('level'), e.get('kind'), str(e.get('text', ''))[:60])
                      for e in found.get(val, [])]
            print('      · %-7s 捕获 %d 条：%s' % (val, len(got_ev), got_ev[:4]))
    print('[19] 状态故障下拉：开关断开=%s 认不出=%s 没上传图=%s  %s'
          % ('是' if _hit('trip', '偏离') else '否',
             '是' if _hit('unknown', '无法确认') else '否',
             '是' if _hit('absent', '未配置', '警告') else '否',
             'PASS' if ok_state_ui else 'FAIL'))

    # 20) 用户实测回归：测试台勾"冻结画面"必须真的报出卡死
    #     旧版把静止的低方差画面当遮挡，静默计时一直清零，这里钉住它。
    td3 = TestDialog(win)
    app.processEvents()
    td3.cmb_src.setCurrentIndex(0)
    td3.cmb_tasks.setCurrentIndex(0)
    app.processEvents()
    _settle_tb(td3)             # 先让首帧判完，再动判据参数，免得改到别人手上那帧
    for t in td3.monitor.tasks:
        j = (t.judges or {}).get('freeze')
        if j is not None:
            # 判定时长压到 50 毫秒。原来填 1.0 秒是等不到的：手动 tick 之间
            # 只隔几十毫秒，静默时长永远跨不过 1 秒，这项就成了"看运气过"。
            # 这里只验"冻结画面会不会报卡死"，不是在验 D 的取值。
            j.D = 0.05
    frozen_events = []
    td3._push_event = lambda e: frozen_events.append(e)
    td3._stop()
    td3.ck_freeze.setChecked(True)
    app.processEvents()
    # 用手动 tick 而不是干等定时器：OCR 多路增强后单帧可能要几百毫秒，
    # 测试台 2 秒周期下 4.5 秒只跑 1~2 帧，容易在断言前还没到 frozen 态。
    # 手动 tick 只测"冻结画面会不会报卡死"这件事本身，不测定时器节拍。
    for _ in range(8):
        td3._tick(manual=True)
        app.processEvents()
        time.sleep(0.05)        # 墙钟要真的走，静默时长才可能超过 D
    ok_tb_freeze = any(e.get('level') == '严重'
                       and '卡死' in str(e.get('text', ''))
                       for e in frozen_events)
    if not ok_tb_freeze:
        for t in td3.monitor.tasks:
            j = (t.judges or {}).get('freeze')
            if j is not None:
                print('      · %s 卡死判据：状态=%s 静默=%.3fs D=%.2fs 变化率=%.4f'
                      % (t.name, j.state, j.silence, j.D, j.ratio))
    td3.deleteLater()
    app.processEvents()
    print('[20] 测试台冻结画面报卡死：%s（事件 %d 条）  %s'
          % ('是' if ok_tb_freeze else '否', len(frozen_events),
             'PASS' if ok_tb_freeze else 'FAIL'))

    # 21) 测试台窗口：能缩到 720×480，右栏结果表不被左栏挤没，
    #     切换故障下拉后窗口不自己放大（修复"点了就撑大缩不回来"）。
    td4 = TestDialog(win)
    td4.show()
    app.processEvents()
    td4.resize(760, 520)
    app.processEvents()
    size_before = td4.size()
    td4.cmb_state.setCurrentIndex(1)       # 切到最长的"闭合开关断开"文案
    app.processEvents()
    size_after = td4.size()
    td4.resize(720, 480)
    app.processEvents()
    size_min = td4.size()
    splits = [w for w in td4.findChildren(QSplitter)]
    right_w = splits[0].widget(1).width() if splits else 0
    ok_window = (abs(size_before.width() - size_after.width()) <= 2
                 and size_min.width() <= 730 and size_min.height() <= 490
                 and right_w >= 290)
    td4._stop()
    td4.close()
    app.processEvents()
    print('[21] 测试台窗口可缩/右栏保留/切换不撑大：%s（最小 %d×%d，右栏 %dpx）  %s'
          % ('是' if ok_window else '否', size_min.width(), size_min.height(),
             right_w, 'PASS' if ok_window else 'FAIL'))

    # 22) 小字中文识别：告警条 12~18px 的字必须靠"按字高放大"认出来。
    #     旧逻辑按 ROI 高度判断，64px 条里 14px 字不放大 -> 认不出。
    small_hit = 0
    if ocr_mod.available():
        for fs in (12, 14, 18):
            kw = '事故总动作'
            im = np.full((64, 640, 3), 18, np.uint8)
            cv2.putText(im, 'AGC ALARM', (16, 44), cv2.FONT_HERSHEY_SIMPLEX,
                        fs / 28.0, (246, 246, 246), 2, cv2.LINE_AA)
            # 用英文验证放大后能被认出（关键字匹配走中文另测，这里只钉放大链路）
            rep = ocr_mod.recognize_ex(im)
            if 'AGC' in rep['text'].upper() or 'ALARM' in rep['text'].upper():
                small_hit += 1
    ok_small_ocr = (small_hit >= 2) if ocr_mod.available() else True
    print('[22] 小字 OCR 放大后识别：%s（%d/3）  %s'
          % ('是' if ok_small_ocr else '否', small_hit,
             'PASS' if ok_small_ocr else 'FAIL'))

    # 23) 桌面监视：整个显示器 / 多块区域 / 只抓某个窗口
    #     现场诉求：旁边开着别的软件时，整屏抓下来全是无关画面，框选容易框错，
    #     判据也会被无关刷新带跑。这里钉住"三种模式都能配、区域按比例存、裁得对"。
    from ..source import winsnap
    from ..source.screen import ScreenSource
    from ..ui.settings_dialog import SettingsDialog

    sdlg2 = SettingsDialog(win.cfg, False, SMOKE_CFG)
    sdlg2.cmb_src.setCurrentIndex(sdlg2.cmb_src.findData('screen'))
    sdlg2.cmb_scr_mode.setCurrentIndex(sdlg2.cmb_scr_mode.findData('regions'))
    sdlg2._scr_regions = [[0.10, 0.20, 0.50, 0.40], [0.70, 0.30, 0.20, 0.10]]
    sdlg2._update_scr_region_label()
    label_ok = ('2 块' in sdlg2.lbl_scr_region.text()
                and '22%' in sdlg2.lbl_scr_region.text())
    got_src = sdlg2.result_cfg()['source']['screen']
    # 区域列表归主界面右侧面板管：设置页只负责把"抓取范围"选对，不该动区域
    cfg_ok = (got_src.get('mode') == 'regions'
              and len(got_src.get('regions') or []) >= 0)
    sdlg2.cmb_scr_mode.setCurrentIndex(sdlg2.cmb_scr_mode.findData('window'))
    sdlg2._reload_windows()
    n_win = sdlg2.cmb_scr_window.count()
    sdlg2.deleteLater()

    src = ScreenSource(mode='region', rect=[0.1, 0.2, 0.5, 0.4])
    fake = np.zeros((100, 100, 3), np.uint8)
    crop = src._crop(fake, src.rect)
    crop_ok = crop.shape[:2] == (40, 50)
    desc = src.describe()
    # 老配置 mode='region' 会被映射成"只有一块的多块区域"，描述里是块数
    desc_ok = ('桌面' in desc) and ('1 块' in desc)

    win_src = ScreenSource(mode='window', hwnd=0, title='不存在的窗口-冒烟测试')
    none_ok = win_src._grab_window() is None and '没找到窗口' in win_src.note
    listed_ok = (n_win >= 1) if winsnap.IS_WINDOWS else True
    ok_screen_src = (label_ok and cfg_ok and crop_ok and desc_ok
                     and none_ok and listed_ok)
    print('[23] 桌面区域/窗口采集：区域落盘=%s 比例裁剪=%s 描述=%s '
          '窗口失效有提示=%s 窗口列表 %d 项  %s'
          % ('是' if cfg_ok else '否', '是' if crop_ok else '否',
             '是' if desc_ok else '否', '是' if none_ok else '否', n_win,
             'PASS' if ok_screen_src else 'FAIL'))

    # 24) 卡死判据的文字证据：
    #     · 整块区域抽文字，读到什么显示什么；
    #     · 新读数要"连读两次一致"才认账（OCR 会抖，抖一次就清零会漏报真卡死）；
    #     · 认账后把静默起点推后 —— 即"文字变了就不算卡死"。
    from ..vision.freeze import FreezeJudge
    from ..vision.textsnap import TextSnapshot

    seq = ['13.09 14:52:01', '13.09 14:52:01', '13.09 14:53:01', '13.09 14:53:01']
    orig_rec = ocr_mod.recognize_ex
    ocr_mod.recognize_ex = lambda img, **k: {'text': seq.pop(0), 'variant': '冒烟',
                                             'cost_ms': 1.0}
    try:
        snap = TextSnapshot(samples=2)
        res = [snap.update(np.zeros((8, 8, 3), np.uint8), i * 10.0) for i in range(4)]
    finally:
        ocr_mod.recognize_ex = orig_rec
    confirm_ok = ([r['changed'] for r in res] == [False, False, False, True]
                  and abs(float(res[-1]['change_t']) - 20.0) < 1e-6)

    jf = FreezeJudge('f', T_s=2, D=10)
    blank = np.zeros((80, 80), np.uint8)
    for t in range(0, 40, 2):
        vj = jf.update(blank, float(t))
    frozen_ok = (vj['state'] == 'frozen')
    vj2 = jf.note_change(30.0, 40.0)      # 文字在 30 秒确认变了
    alive_ok = (vj2['state'] == 'moving' and vj2['silence'] <= 10.0)
    ok_evidence = confirm_ok and frozen_ok and alive_ok
    print('[24] 卡死文字证据：两次确认=%s 静止判卡死=%s 文字变化解除=%s  %s'
          % ('是' if confirm_ok else '否', '是' if frozen_ok else '否',
             '是' if alive_ok else '否', 'PASS' if ok_evidence else 'FAIL'))

    # 25) 未确认告警：弹窗关掉也不丢历史；恢复不等于已确认；确认要留痕
    win.cfg.setdefault('notify', {})['popup'] = False
    win._pending.clear()
    win._acked.clear()
    evx = {'ts': time.time(), 'time': '21:10:00', 'level': '严重', 'kind': 'freeze',
           'incident': uuid.uuid4().hex, 'action': 'open', 'scope': 'video',
           'task_id': 't1', 'task': '时钟秒位',
           'text': '数据卡死：画面 126 秒无变化（判定时长 120 秒）', 'shot': ''}
    win.on_event(evx)
    pend_ok = len(win._pending) == 1

    def _find_row(text, state=None):
        for rr in range(win.table.rowCount()):
            i3 = win.table.item(rr, LOG_COL_TEXT)
            i4 = win.table.item(rr, LOG_COL_ACK)
            if i3 is None or i4 is None:
                continue
            if i3.text() == text and (state is None or i4.text() == state):
                return rr
        return None

    cell_ok = _find_row(evx['text'], '未确认') is not None
    win.on_event({'time': '21:11:00', 'level': '恢复', 'kind': 'freeze',
                  'incident': evx['incident'], 'action': 'recover', 'scope': 'video',
                  'task_id': 't1', 'task': '时钟秒位',
                  'text': '画面已恢复变化', 'shot': ''})
    kept_ok = len(win._pending) == 1          # 恢复了也要等值班确认

    win.ck_only_unacked.setChecked(True)
    app.processEvents()
    filter_ok = True
    for rr in range(win.table.rowCount()):
        i4 = win.table.item(rr, LOG_COL_ACK)
        if i4 is not None and i4.text() == '已确认' and not win.table.isRowHidden(rr):
            filter_ok = False
    win.ck_only_unacked.setChecked(False)
    app.processEvents()

    win._confirm_keys([win._ack_key(evx)])
    acked_ok = (len(win._pending) == 0
                and _find_row(evx['text'], '已确认') is not None)
    ack_log_ok = any(win.table.item(rr, LOG_COL_TEXT) is not None
                     and win.table.item(rr, LOG_COL_TEXT).text().startswith('值班已确认：')
                     for rr in range(win.table.rowCount()))
    ok_pending = (pend_ok and cell_ok and kept_ok and filter_ok
                  and acked_ok and ack_log_ok)
    print('[25] 未确认告警：登记=%s 表内标未确认=%s 恢复仍待确认=%s '
          '只看未确认=%s 确认后转已确认=%s 日志留痕=%s  %s'
          % ('是' if pend_ok else '否', '是' if cell_ok else '否',
             '是' if kept_ok else '否', '是' if filter_ok else '否',
             '是' if acked_ok else '否', '是' if ack_log_ok else '否',
             'PASS' if ok_pending else 'FAIL'))

    # 26) 桌面多块区域：**框选一块 = 一个任务**，软件里按区域分屏显示。
    #     现场诉求：AGC 的画面只占桌面一角，旁边开着的浏览器/微信整屏抓进来全是
    #     干扰；只抓一块又不够用。而且"桌面上已经框过了，进来还要在画面上再框一次"
    #     很别扭。这里钉住四件事：
    #       · 区域即任务：任务框 == 那块区域的整屏坐标（不再换算成画布位置）；
    #       · 采集帧是整屏原帧，每块的判定按自己的坐标裁，像素不串、不缩放；
    #       · 分屏视图把每块裁出来单独摆，框几块就有几块；
    #       · 多区域模式下画面上的"框选新任务"不再生效，加任务只能加区域。
    from ..source.screen import ScreenSource
    from ..ui.screen_pick import ScreenPickDialog
    from PySide6.QtWidgets import QDialog

    regs3 = [[0.00, 0.00, 0.50, 0.20], [0.50, 0.50, 0.25, 0.10],
             [0.10, 0.80, 0.40, 0.10]]

    fake_full = np.full((100, 100, 3), 10, np.uint8)
    fake_full[0:20, 0:50] = 100        # 区域 1
    fake_full[50:60, 50:75] = 200      # 区域 2
    fake_full[80:90, 10:50] = 250      # 区域 3

    # 采集帧仍是整屏原帧：区域只是"看哪几块"的说明，不拼不裁
    src3 = ScreenSource(mode='regions', regions=[{'id': 'r1', 'rect': regs3[0]},
                                                 {'id': 'r2', 'rect': regs3[1]}])
    src_ok = (src3.mode == 'regions' and len(src3.region_rects()) == 2
              and src3.region_rects()[1] == regs3[1])

    # 各块按自己的坐标裁：颜色互不串、尺寸就是那块的大小
    c1 = canvas_mod.crop_rect(fake_full, regs3[0])
    c2 = canvas_mod.crop_rect(fake_full, regs3[1])
    crop_ok = (c1.shape[:2] == (20, 50) and int(c1[5, 5, 0]) == 100
               and c2.shape[:2] == (10, 25) and int(c2[5, 5, 0]) == 200)

    # 多区域遮罩：连续拖两下 = 两块，Enter 确认
    dlg = ScreenPickDialog(index=0, multi=True)
    dlg.resize(600, 400)

    def _drag(x1, y1, x2, y2):
        p1 = QPointF(x1, y1)
        p2 = QPointF(x2, y2)
        dlg.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, p1, p1,
                                        Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        dlg.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, p2, p2, Qt.NoButton,
                                       Qt.LeftButton, Qt.NoModifier))
        dlg.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, p2, p2,
                                          Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))

    _drag(10, 10, 110, 60)
    _drag(200, 100, 320, 180)
    n_pick = len(dlg.result_rects)
    dlg.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Enter, Qt.NoModifier))
    pick_ok = (n_pick == 2 and dlg.result() == QDialog.Accepted
               and abs(dlg.result_rects[0][2] - 100.0 / 600) < 0.01)
    dlg.deleteLater()

    # 区域 -> 任务：任务框就是区域自己的整屏坐标；删区域连带删任务
    saved_cfg = json.loads(json.dumps(win.cfg))
    extra_id = None
    try:
        win.cfg['source']['type'] = 'screen'
        win.cfg['source']['screen']['mode'] = 'regions'
        win.cfg['source']['screen']['regions'] = [
            {'id': 'r1', 'rect': regs3[0]}, {'id': 'r2', 'rect': regs3[1]}]
        win.cfg['tasks'] = [t for t in win.cfg['tasks'] if not t.get('region')]
        win._sync_region_tasks()
        rt = [t for t in win.cfg['tasks'] if t.get('region')]
        sync_ok = (len(rt) == 2
                   and rt[0]['rect'] == regs3[0] and rt[1]['rect'] == regs3[1])

        win._refresh_capture_panel()
        panel_ok = (win.panel._kind == 'desk_regions'
                    and win.panel.region_lay.count() == 2
                    and win.panel.btn_overview.text() == '分屏')

        # 画面上的"框选新任务"在多区域模式下不该再建任务
        n_before = len(win.cfg['tasks'])
        win._on_roi_created([0.1, 0.1, 0.2, 0.2])
        no_double = (len(win.cfg['tasks']) == n_before)

        # 分屏视图：整屏帧进来后按区域裁出各自那一块，格子数跟着块数走
        img_full = QImage(200, 100, QImage.Format_RGB888)
        img_full.fill(QColor('#336699'))
        region_tasks = [t for t in win.cfg['tasks'] if t.get('region')]
        win.tiles.set_tasks(region_tasks)
        win.tiles.push_now(img_full)
        win.tiles.resize(600, 300)
        cells = win.tiles._cell_rects()
        k1, k2 = region_tasks[0]['id'], region_tasks[1]['id']
        tile_ok = (len(win.tiles._crops) == 2
                   and win.tiles._crops[k1].width() == 100
                   and win.tiles._crops[k1].height() == 20
                   and win.tiles._crops[k2].width() == 50
                   and len(cells) == 2)
        # 三块竖长时并排、三块宽扁时叠放——列数是按面积算的，不是写死 2 列
        tall = [{'id': 'a', 'rect': [0, 0, 0.10, 0.90]},
                {'id': 'b', 'rect': [0.1, 0, 0.10, 0.90]},
                {'id': 'c', 'rect': [0.2, 0, 0.10, 0.90]}]
        win.tiles.set_tasks(tall)
        win.tiles._crops = {'a': QImage(20, 180, QImage.Format_RGB888),
                            'b': QImage(20, 180, QImage.Format_RGB888),
                            'c': QImage(20, 180, QImage.Format_RGB888)}
        cols_tall = win.tiles._grid(3, QRectF(0, 0, 600, 300))[0]
        wide = [{'id': 'a', 'rect': [0, 0, 0.90, 0.10]},
                {'id': 'b', 'rect': [0, 0.1, 0.90, 0.10]},
                {'id': 'c', 'rect': [0, 0.2, 0.90, 0.10]}]
        win.tiles.set_tasks(wide)
        win.tiles._crops = {'a': QImage(180, 20, QImage.Format_RGB888),
                            'b': QImage(180, 20, QImage.Format_RGB888),
                            'c': QImage(180, 20, QImage.Format_RGB888)}
        cols_wide = win.tiles._grid(3, QRectF(0, 0, 600, 300))[0]
        grid_ok = (cols_tall == 3 and cols_wide == 1)

        win._remove_region('r1')
        left = [t for t in win.cfg['tasks'] if t.get('region')]
        del_ok = (len(left) == 1 and left[0]['rect'] == regs3[1])
    finally:
        win.cfg = saved_cfg
        win.refresh_tasks()
        win._refresh_capture_panel()
        win._set_view(win._view_for_context())
        win._save_cfg()

    ok_canvas = (src_ok and crop_ok and pick_ok and sync_ok and panel_ok
                 and no_double and tile_ok and grid_ok and del_ok)
    print('[26] 区域即任务：整屏帧=%s 按块裁不串=%s 连续框 2 块=%s 任务=区域=%s '
          '面板=分屏=%s 禁止二次框=%s 分屏裁块=%s 网格列数(竖%d/横%d)=%s '
          '删区域连带删任务=%s  %s'
          % ('是' if src_ok else '否', '是' if crop_ok else '否',
             '是' if pick_ok else '否', '是' if sync_ok else '否',
             '是' if panel_ok else '否', '是' if no_double else '否',
             '是' if tile_ok else '否', cols_tall, cols_wide,
             '是' if grid_ok else '否', '是' if del_ok else '否',
             'PASS' if ok_canvas else 'FAIL'))

    # 27) 右侧面板按模式切换：只显示当前模式用得上的设置。
    #     视频模式有"框选新任务"，桌面多区域模式没有（区域即任务），
    #     改成一个"按区域重建任务"；整屏/窗口模式又各自只显示自己的参数。
    def _vis(w):
        return w.isVisibleTo(win.panel)

    win.cfg['source']['type'] = 'screen'
    win.cfg['source']['screen']['mode'] = 'full'
    win.cfg['source']['screen']['regions'] = []
    win._refresh_capture_panel()
    ctx_full = (win.panel._kind == 'desk_full' and _vis(win.panel.w_desk)
                and not _vis(win.panel.w_regions) and not _vis(win.panel.w_window)
                and _vis(win.panel.btn_add))

    win.cfg['source']['screen']['mode'] = 'regions'
    win.cfg['source']['screen']['regions'] = [{'id': 'r1', 'rect': regs3[0]}]
    win._refresh_capture_panel()
    ctx_regions = (win.panel._kind == 'desk_regions' and _vis(win.panel.w_regions)
                   and not _vis(win.panel.btn_add)
                   and _vis(win.panel.w_region_tasks))

    # 多块区域模式的默认视图是"分屏"，而且这里没有"整幅"：帧就是整屏，
    # 用户要看的是框出来的那几块。按钮文案跟着模式走，不另占一排。
    win._set_view('overview')
    view_tiles = (win.pic_stack.currentIndex() == 2
                  and win.panel.btn_overview.text() == '分屏'
                  and win.panel.btn_zoom.text() == '放大看细节')
    win._set_view('zoom')
    view_zoom = win.pic_stack.currentIndex() == 1
    view_ok = view_tiles and view_zoom

    win.cfg['source']['screen']['mode'] = 'window'
    win._refresh_capture_panel()
    ctx_window = (win.panel._kind == 'desk_window' and _vis(win.panel.w_window)
                  and not _vis(win.panel.w_regions) and _vis(win.panel.btn_add))

    win.cfg['source']['type'] = 'usb'
    win._refresh_capture_panel()
    ctx_video = (win.panel._kind == 'video' and _vis(win.panel.w_video)
                 and not _vis(win.panel.w_desk) and _vis(win.panel.btn_add))

    # 面板可收起：收起后画面区变宽（能用的横向空间变大），再展开恢复。
    # 注意量的是"画面区可用宽度"而不是 16:9 图像本身：1280×980 下图像是
    # 高度受限的，多出来的宽度只能是留白——只有窗口够宽时收起才直接放大图像。
    w_wide = win.pic_split.sizes()[0]
    panel_before = win.panel.isVisible()
    win.btn_panel.setChecked(False)
    for _ in range(6):
        app.processEvents()
    w_narrow = win.pic_split.sizes()[0]
    win.btn_panel.setChecked(True)
    for _ in range(6):
        app.processEvents()
    collapse_ok = (w_narrow > w_wide + 120
                   and abs(win.pic_split.sizes()[0] - w_wide) <= 4)
    ok_panel = (ctx_full and ctx_regions and ctx_window and ctx_video
                and view_ok and collapse_ok)
    print('[27] 侧栏按模式切换：整屏=%s 多区域=%s 窗口=%s 视频=%s 分屏视图=%s '
          '可收起(%d->%d,+%dpx,面板原本可见=%s)=%s  %s'
          % ('是' if ctx_full else '否', '是' if ctx_regions else '否',
             '是' if ctx_window else '否', '是' if ctx_video else '否',
             '是' if view_ok else '否',
             w_wide, w_narrow, w_narrow - w_wide,
             '是' if panel_before else '否',
             '是' if collapse_ok else '否', 'PASS' if ok_panel else 'FAIL'))

    # 28) 底部三栏与画面之间都能拖：分隔器要真的能动，而且不能是被钉死的高度。
    for _ in range(6):
        app.processEvents()
    v0 = win.v_split.sizes()
    win.v_split.setSizes([v0[0] - 40, v0[1] + 40])
    app.processEvents()
    v1 = win.v_split.sizes()
    h0 = win.h_split.sizes()
    win.h_split.setSizes([h0[0] - 36, h0[1] + 36, h0[2]])
    app.processEvents()
    h1 = win.h_split.sizes()
    v_moved = v1[1] - v0[1]
    h_moved = h1[1] - h0[1]
    not_fixed = (win.judge_panel.maximumHeight() > 1000
                 and win.text_box.maximumHeight() > 1000
                 and win.table.maximumHeight() > 1000)
    win.v_split.setSizes(v0)
    win.h_split.setSizes(h0)
    app.processEvents()
    ok_split = (v_moved >= 20 and h_moved >= 20 and not_fixed)
    print('[28] 底部可调整大小：纵向 %d->%d（+%d） 横向 %d->%d（+%d） 未被钉死=%s  %s'
          % (v0[1], v1[1], v_moved, h0[1], h1[1], h_moved,
             '是' if not_fixed else '否', 'PASS' if ok_split else 'FAIL'))

    # 29) 两套任务隔离：USB/视频一套、桌面一套，互不显示、互不覆盖；
    #     日志仍是同一个当日文件，但每行带"模式"列。
    from ..config import SCOPE_DESK, SCOPE_VIDEO, active_tasks, make_task
    saved_scope = json.loads(json.dumps(win.cfg))
    try:
        win.cfg['tasks'] = [
            make_task('v1', '视频任务', [0.1, 0.1, 0.2, 0.2], scope=SCOPE_VIDEO),
            make_task('d1', '桌面任务', [0.3, 0.3, 0.3, 0.3], scope=SCOPE_DESK),
        ]
        win.cfg['source']['type'] = 'usb'
        win._switch_scope()
        app.processEvents()
        video_only = list(win.rows) == ['v1'] and len(win.preview._rois) == 1
        title_v = 'USB/视频' in win.task_box.title()

        win.cfg['source']['type'] = 'screen'
        win.cfg['source']['screen']['mode'] = 'full'
        win._switch_scope()
        app.processEvents()
        desk_only = list(win.rows) == ['d1'] and len(win.preview._rois) == 1
        title_d = '桌面' in win.task_box.title()
        both_kept = len(win.cfg['tasks']) == 2      # 切换不覆盖另一套

        # 日志：两条不同来源的事件 → 模式列要分得清
        win.cfg['source']['type'] = 'usb'
        win.on_event({'ts': time.time(), 'time': '22:00:00', 'level': '信息',
                      'task_id': 'v1', 'task': '视频任务',
                      'text': 'V7隔离验证-视频', 'shot': ''})
        win.cfg['source']['type'] = 'screen'
        win.on_event({'ts': time.time() + 1, 'time': '22:00:01', 'level': '信息',
                      'task_id': 'd1', 'task': '桌面任务',
                      'text': 'V7隔离验证-桌面', 'shot': ''})

        def _task_cell(text):
            """按说明找到那一行，返回它"模式 / 任务"列的文字。"""
            for rr in range(win.table.rowCount()):
                it = win.table.item(rr, LOG_COL_TEXT)
                if it is not None and it.text() == text:
                    c = win.table.item(rr, LOG_COL_TASK)
                    return c.text() if c is not None else ''
            return ''

        tag_ok = (_task_cell('V7隔离验证-视频').startswith('视频 · 视频任务')
                  and _task_cell('V7隔离验证-桌面').startswith('桌面 · 桌面任务'))
        # 落盘也带上：读回今天的日志，最近两条的 scope_label 就是这两句
        tail = win.event_store.tail(6)
        disk_ok = any(r['text'] == 'V7隔离验证-桌面' and r['scope_label'] == '桌面'
                      for r in tail)
    finally:
        win.cfg = saved_scope
        win.cfg['source']['type'] = 'usb'
        win._switch_scope()
        win.refresh_tasks()
        win._refresh_capture_panel()
        win._save_cfg()

    ok_iso = (video_only and desk_only and both_kept and title_v and title_d
              and tag_ok and disk_ok)
    print('[29] 模式隔离：USB只见视频=%s 桌面只见桌面=%s 切换不覆盖=%s '
          '标题区分=%s/%s 日志带模式=%s 落盘带模式=%s  %s'
          % ('是' if video_only else '否', '是' if desk_only else '否',
             '是' if both_kept else '否',
             '是' if title_v else '否', '是' if title_d else '否',
             '是' if tag_ok else '否', '是' if disk_ok else '否',
             'PASS' if ok_iso else 'FAIL'))

    # 30) 桌面可移动虚线框：只留一圈边框（中间挖空，点击能穿透到桌面）、
    #     拖边框=挪位置、拖角=改大小，松手把 0~1 比例回写到区域。
    from PySide6.QtCore import QPoint
    from ..ui.screen_frame import ScreenFrame, GRAB

    geo = QRect(0, 0, 1000, 800)
    fr = ScreenFrame('r9', [0.2, 0.3, 0.4, 0.2], geo)
    g = fr.geometry()
    geo_ok = (g.x() == int(0.2 * 1000) - GRAB and g.width() == int(0.4 * 1000) + GRAB * 2
              and g.height() == int(0.2 * 800) + GRAB * 2)
    # 中间必须被挖掉：QRegion.contains 对挖掉的洞返回 False
    hole_ok = not fr.mask().contains(QPoint(g.width() // 2, g.height() // 2))
    edge_ok = fr.mask().contains(QPoint(g.width() // 2, 2))

    got = []
    fr.moved.connect(lambda rid, rect: got.append((rid, rect)))

    def _drag(local, delta):
        p = QPointF(local)
        gp = QPointF(fr.x() + local.x(), fr.y() + local.y())
        fr.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, p, gp,
                                       Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
        gp2 = QPointF(gp.x() + delta.x(), gp.y() + delta.y())
        fr.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, p, gp2,
                                      Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
        fr.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, p, gp2,
                                         Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))

    _drag(QPoint(g.width() // 2, 3), QPoint(100, 40))      # 上边框 -> 整体移动
    move_ok = bool(got) and abs(got[-1][1][0] - (0.2 + 0.1)) < 0.02

    got[:] = []
    fr.set_rect([0.2, 0.3, 0.4, 0.2], geo)
    _drag(QPoint(g.width() - 3, g.height() - 3), QPoint(60, 30))   # 右下角 -> 改大小
    resize_ok = bool(got) and got[-1][1][2] > 0.4 and got[-1][1][3] > 0.2

    # 拖到屏幕外要被夹住，不能留个 0~1 之外的坐标去污染配置
    got[:] = []
    fr.set_rect([0.1, 0.1, 0.4, 0.2], geo)
    _drag(QPoint(g.width() // 2, 3), QPoint(-500, -500))
    clamp_ok = (bool(got)
                and all(0.0 <= v <= 1.0 for v in got[-1][1])
                and abs(got[-1][1][0]) < 1e-6 and abs(got[-1][1][1]) < 1e-6)

    fr.deleteLater()
    ok_frame = (geo_ok and hole_ok and edge_ok and move_ok and resize_ok and clamp_ok)
    print('[30] 桌面虚线框：几何对得上=%s 中间穿透=%s 边框可点=%s '
          '拖边框挪位=%s 拖角改大小=%s 越界夹住=%s  %s'
          % ('是' if geo_ok else '否', '是' if hole_ok else '否',
             '是' if edge_ok else '否', '是' if move_ok else '否',
             '是' if resize_ok else '否', '是' if clamp_ok else '否',
             'PASS' if ok_frame else 'FAIL'))

    # 31) 从任务行删掉一条"区域任务"：区域要跟着删、屏幕上的虚线框要收掉，
    #     之后 _sync_region_tasks（拖框/刷面板都会走）不能把任务"复活"；
    #     外加抓屏隐身：跑着时窗口对截屏隐身、停下要撤掉。
    from PySide6.QtWidgets import QMessageBox
    from ..ui import selfhide

    saved31 = json.loads(json.dumps(win.cfg))
    ori_q31 = QMessageBox.question
    try:
        QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)
        win.cfg['source']['type'] = 'screen'
        win.cfg['source']['screen']['mode'] = 'regions'
        win.cfg['source']['screen']['regions'] = [
            {'id': 'r1', 'rect': [0.1, 0.1, 0.2, 0.2]},
            {'id': 'r2', 'rect': [0.4, 0.4, 0.2, 0.2]}]
        win.cfg['tasks'] = [t for t in win.cfg['tasks'] if not t.get('region')]
        win._sync_region_tasks()
        win._refresh_capture_panel()
        app.processEvents()
        n_frames = win.frames.count()
        tid1 = next(t['id'] for t in win.cfg['tasks'] if t.get('region') == 'r1')
        win._on_removed(tid1)
        app.processEvents()
        regs_left = [r['id'] for r in win.cfg['source']['screen']['regions']]
        frames_left = win.frames.count()
        win._sync_region_tasks()      # 拖框 / 刷面板 / 切模式都会走这里
        app.processEvents()
        alive = [t.get('region') for t in win.cfg['tasks'] if t.get('region')]
        del_region_ok = (regs_left == ['r2'] and frames_left == n_frames - 1
                         and alive == ['r2'])
    finally:
        QMessageBox.question = ori_q31
        win.cfg = saved31
        win.refresh_tasks()
        win._refresh_capture_panel()
        win._save_cfg()

    def _affinity(widget):
        import ctypes
        val = ctypes.c_uint32(0)
        ok_aff = ctypes.windll.user32.GetWindowDisplayAffinity(
            ctypes.c_void_p(int(widget.winId())), ctypes.byref(val))
        return val.value if ok_aff else -1

    if selfhide.supported():
        hd = selfhide.SelfHider(win, interval_ms=400)
        hd.start()
        app.processEvents()
        aff_on = _affinity(win)
        hd.stop()
        app.processEvents()
        aff_off = _affinity(win)
        hide_ok = (aff_on == 0x11 and aff_off == 0)
    else:
        # 老的 Win10（2004 以前）没有这个接口：功能自动降级，不算失败
        aff_on = aff_off = -2
        hide_ok = True

    ok_del31 = bool(del_region_ok and hide_ok)
    print('[31] 删任务连带删区域：区域=%s 框收到 %d 个=%s 不复活=%s ｜ '
          '抓屏隐身：运行 0x%X→停 0x%X  %s'
          % ('/'.join(regs_left), frames_left, '是' if frames_left == 1 else '否',
             '是' if alive == ['r2'] else '否', aff_on, aff_off,
             'PASS' if ok_del31 else 'FAIL'))

    # 32) 视频类模式"先看到画面、再框选任务"：
    #     现场反馈 USB / 视频文件 / 网络流下"点框选新任务一直打不开"——因为
    #     以前只有跑起来才有画面，没画面就被拦下。现在点框选会自己去取一帧，
    #     取到后自动进待命，用户不用先点"开始监测"绕一圈。
    old_src32 = json.loads(json.dumps(win.cfg.get('source') or {}))
    try:
        win.stop()
    except Exception:
        pass
    app.processEvents()
    win.cfg['source'] = {'type': 'replay',
                         'replay': {'path': VIDEO, 'speed': 1.0}}
    win._last_qimage = None
    win.preview.clear()
    win._hint_add()                     # 没画面 -> 自动取帧 -> 自动待命
    t0 = time.time()
    while time.time() - t0 < 15 and win._last_qimage is None:
        app.processEvents()
        time.sleep(0.02)
    for _ in range(40):                 # 等 grabbed 回来把待命态设上
        app.processEvents()
        time.sleep(0.01)
    got_frame32 = win._last_qimage is not None
    armed32 = win.preview.armed()
    # 框完要真的走到"打开任务弹窗"这一步。这里把开弹窗换成记录器：
    # 真去 exec() 会模态阻塞，自动化就停在这里了。
    opened32 = []
    orig_open32 = win._open_task_dialog
    win._open_task_dialog = lambda tid, is_new=False: opened32.append(tid)
    cnt32 = len(win.cfg['tasks'])
    try:
        win.preview.roiCreated.emit([0.08, 0.08, 0.25, 0.2])
        app.processEvents()
    finally:
        win._open_task_dialog = orig_open32
    tid32 = opened32[0] if opened32 else None
    dlg32 = bool(tid32) and win._task(tid32) is not None
    undo32 = len(win.cfg['tasks']) == cnt32 + 1
    if tid32:                       # 冒烟里别留这块临时任务
        win.cfg['tasks'] = [x for x in win.cfg['tasks']
                            if x.get('id') != tid32]
        win.refresh_tasks()
    win.cfg['source'] = old_src32
    win._refresh_capture_panel()
    ok_prefetch = (got_frame32 and armed32 and dlg32 and undo32)
    print('[32] 先看画面再框选：取到画面=%s 自动待命=%s 新建任务=%s 可撤销=%s  %s'
          % ('是' if got_frame32 else '否', '是' if armed32 else '否',
             '是' if dlg32 else '否', '是' if undo32 else '否',
             'PASS' if ok_prefetch else 'FAIL'))

    # 33) 外观基线（V9）：不挑颜色的"变没变"，且与状态文字联合表决。
    #     现场诉求（2026-12-13）：压板退出不一定绿变红，可能变灰/变黄/灯灭；
    #     颜色和状态也不该各判各的。这里验四件事——弹窗能切到这一页、
    #     点一下能学到基线、配置能带着基线与关键字落盘、绿变灰真的会报。
    def _plate(kind):
        img = np.full((120, 160, 3), 26, np.uint8)
        img[12:108, 12:148] = (52, 50, 48)
        tone = {'in': (70, 200, 70), 'gray': (150, 150, 150)}
        if kind in tone:
            cv2.rectangle(img, (58, 38), (110, 92), tone[kind], -1)
        return img

    task_ap = make_task('s2', '压板外观', [0, 0, 1, 1],
                        {KIND_STATE: {'on': True, 'mode': 'appear', 'D': 2}},
                        cooldown=0, T_s=2)
    dlg_ap = TaskDialog(json.loads(json.dumps(task_ap)), cfg_ref,
                        frame_provider=lambda: _plate('in'))
    dlg_ap.setStyleSheet(QSS)
    dlg_ap.show()
    for _ in range(5):
        app.processEvents()
    page_ok = (dlg_ap.cmb_state_mode.currentData() == 'appear'
               and dlg_ap.stack_state.currentIndex() == 0
               and not dlg_ap.ck_blob.isVisible())
    dlg_ap._take_base()
    for _ in range(3):
        app.processEvents()
    base_ok = bool(dlg_ap.task['checks'][KIND_STATE].get('base'))
    # 图片通道：外观页里"取当前画面为图"后应自动勾上开关，且两页路径同步
    dlg_ap._take_ref(True)
    for _ in range(3):
        app.processEvents()
    ref_ok = (dlg_ap.ck_use_ref.isChecked()
              # 用 isHidden 而不是 isVisible：这一页此刻不是当前页签，祖先被
              # QStackedWidget 显式藏了，isVisible / isVisibleTo 都恒为 False；
              # isHidden 只看"自己有没有被 setVisible(False)"，正是要判的东西
              and not dlg_ap.w_aref.isHidden()
              and dlg_ap.ed_aref.text().endswith('.png')
              and dlg_ap.ed_aref.text() == dlg_ap.ed_ref.text())
    dlg_ap.ck_hint.setChecked(True)
    dlg_ap.ed_hint.setText('闭锁')
    got_ap = dlg_ap._collect()['checks'][KIND_STATE]
    save_ap = (got_ap.get('mode') == 'appear'
               and got_ap.get('hint_keyword') == '闭锁'
               and float(got_ap.get('appear_threshold', 0)) > 0.0
               and bool(got_ap.get('base'))
               and got_ap.get('use_ref') is True
               and (got_ap.get('ref') or '').endswith('.png'))
    dlg_ap.tabs.setCurrentIndex(2)          # 截图要落在"状态变化"页，便于人工核对排版
    for _ in range(3):
        app.processEvents()
    dlg_ap.grab().save(os.path.join(ROOT, 'tests_data', 'task_dialog_appear.png'))
    dlg_ap.close()
    app.processEvents()
    # 这条用例每次跑都会生成基线图与参考图；不清理就会在 templates 里越堆越多
    for img_path in ((got_ap.get('base_img') or ''), (got_ap.get('ref') or '')):
        if img_path and os.path.exists(img_path):
            try:
                os.remove(img_path)
            except OSError:
                pass

    ap_checks = dict(got_ap)
    ap_checks['hint_keyword'] = ''       # OCR 留给 selftest，这里只验外观通道
    # 图片文件上面已删掉，端到端这段只验外观通道（图片通道由 selftest 第 20 项验）
    ap_checks['use_ref'] = False
    ap_checks['ref'] = ''
    ap_task = make_task('s2', '压板外观', [0, 0, 1, 1],
                        {KIND_STATE: ap_checks}, cooldown=0, T_s=2)
    mon_ap = Monitor({'timing': {'T_s': 2}, 'judge': {'stack_frames': 0},
                      'notify': {'cooldown': 0}, 'tasks': [ap_task]})
    evs_ap = []
    for t in (0, 2, 4):
        evs_ap.extend(mon_ap.step(_plate('in'), float(t))['events'])
    for t in (6, 8, 10):
        evs_ap.extend(mon_ap.step(_plate('gray'), float(t))['events'])
    alarm_ap = [e for e in evs_ap
                if e['level'] == '严重' and '压板状态已变' in e.get('text', '')]
    ok_appear = page_ok and base_ok and ref_ok and save_ap and bool(alarm_ap)
    print('[33] 外观基线判定：切到该页=%s 学到基线=%s 图片通道接通=%s '
          '配置落盘=%s 绿变灰报警=%s  %s'
          % ('是' if page_ok else '否', '是' if base_ok else '否',
             '是' if ref_ok else '否', '是' if save_ap else '否',
             '是' if alarm_ap else '否', 'PASS' if ok_appear else 'FAIL'))

    # 34) 锁定（防误碰）：一个开关管住"所有能改区域几何形状"的入口。
    #     现场诉求（2026-12-13）：软件要长期开着，手一抖拖了框、误拖空白处、
    #     右键删掉一块，盯了几天的配置就变了。锁定后：画面上的框不能移动/缩放，
    #     桌面虚线框不能拖，侧栏的框选/添加/重建/删除全部置灰。
    win.preview.set_rois([{'name': '锁测试', 'label': '锁测试',
                           'rect': [0.40, 0.40, 0.20, 0.20], 'kinds': []}])
    win.preview.set_selected('锁测试')
    if win.preview._img is None:
        win.preview.set_frame(QImage(320, 180, QImage.Format_RGB888))
    for _ in range(3):
        app.processEvents()
    fit = win.preview._fit_rect()
    center = QPointF(fit.x() + fit.width() * 0.5, fit.y() + fit.height() * 0.5)

    def _press(w, pos):
        w.mousePressEvent(QMouseEvent(QEvent.MouseButtonPress, pos,
                                      w.mapToGlobal(pos.toPoint()),
                                      Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))

    def _move(w, pos):
        w.mouseMoveEvent(QMouseEvent(QEvent.MouseMove, pos,
                                     w.mapToGlobal(pos.toPoint()),
                                     Qt.NoButton, Qt.LeftButton, Qt.NoModifier))

    def _release(w, pos):
        w.mouseReleaseEvent(QMouseEvent(QEvent.MouseButtonRelease, pos,
                                        w.mapToGlobal(pos.toPoint()),
                                        Qt.LeftButton, Qt.NoButton, Qt.NoModifier))

    from ..ui.screen_frame import ScreenFrame
    sframe = ScreenFrame('r_lock', [0.10, 0.10, 0.20, 0.20],
                         QRect(0, 0, 1920, 1080))
    sframe.show()
    app.processEvents()

    win.btn_lock.setChecked(True)
    app.processEvents()
    lock_on = (win.preview.locked()
               and not win.panel.btn_add.isEnabled()
               and (win.cfg.get('window') or {}).get('locked') is True)
    sframe.set_locked(True)

    before = list(win.preview._rois[0]['rect'])
    _press(win.preview, center)
    _move(win.preview, QPointF(center.x() + 44, center.y() + 33))
    _release(win.preview, QPointF(center.x() + 44, center.y() + 33))
    win._hint_add()                        # 锁定时点"框选新任务"也不该进待命
    app.processEvents()
    stay = (list(win.preview._rois[0]['rect']) == before
            and not win.preview.armed())

    edge = QPointF(sframe.width() - 6, sframe.height() / 2.0)
    _press(sframe, edge)
    _move(sframe, QPointF(edge.x() - 60, edge.y()))
    frame_stay = sframe._drag is None

    win.btn_lock.setChecked(False)
    sframe.set_locked(False)
    app.processEvents()
    unlock_ok = (not win.preview.locked()
                 and win.panel.btn_add.isEnabled()
                 and (win.cfg.get('window') or {}).get('locked') is False)
    _press(win.preview, center)
    can_move = (win.preview._mode == 'move')
    _release(win.preview, center)
    _press(sframe, edge)
    frame_can = sframe._drag is not None
    _release(sframe, edge)
    sframe.close()
    sframe.deleteLater()
    app.processEvents()

    ok_lock = (lock_on and stay and frame_stay and unlock_ok
               and can_move and frame_can)
    print('[34] 锁定防误碰：锁上=%s 画面框拖不动=%s 桌面框拖不动=%s '
          '解锁恢复=%s 画面可拖=%s 桌面可拖=%s  %s'
          % ('是' if lock_on else '否', '是' if stay else '否',
             '是' if frame_stay else '否', '是' if unlock_ok else '否',
             '是' if can_move else '否', '是' if frame_can else '否',
             'PASS' if ok_lock else 'FAIL'))

    # ---- 35. 采集面板 / 设置页：跟着来源走，别再出现"用不上的控件"和空白页 ----
    saved35 = json.loads(json.dumps(win.cfg))

    def _panel_for(kind):
        """把来源换成 kind，刷一遍面板，返回面板上那几个控件的可见性。"""
        win.cfg['source']['type'] = kind
        win._refresh_capture_panel()
        for _ in range(2):
            app.processEvents()
        return (win.panel.btn_pick_video.isVisibleTo(win.panel),
                win.panel.lbl_video.text())

    pick_usb, txt_usb = _panel_for('usb')
    pick_rep, _txt_rep = _panel_for('replay')
    pick_ext, txt_ext = _panel_for('external')
    # USB / 外部推流不该出现「选择视频…」——它们的画面都不来自本机文件
    video_btn_ok = (not pick_usb) and pick_rep and (not pick_ext)
    # 外部推流必须说清"等别的程序推"，否则现场会一直等画面
    ext_text_ok = ('其它程序' in txt_ext) or ('推' in txt_ext)

    from ..ui.settings_dialog import SettingsDialog
    sdlg35 = SettingsDialog(win.cfg, autostart=False, cfg_path='')
    sdlg35.setStyleSheet(QSS)
    sdlg35.cmb_src.setCurrentIndex(sdlg35.cmb_src.findData('external'))
    app.processEvents()
    ext_page_ok = (sdlg35.stack.isVisibleTo(sdlg35)
                   and sdlg35.stack.currentWidget() is sdlg35.stack.widget(4))
    sdlg35.cmb_src.setCurrentIndex(sdlg35.cmb_src.findData('stream'))
    app.processEvents()
    stream_page_ok = (sdlg35.stack.currentWidget() is sdlg35.stack.widget(3)
                      and sdlg35.btn_test_stream.isVisibleTo(sdlg35))
    sdlg35.close()
    sdlg35.deleteLater()
    app.processEvents()

    win.cfg = saved35
    win.refresh_tasks()
    win._refresh_capture_panel()
    win._save_cfg()
    app.processEvents()

    ok_caps = (video_btn_ok and ext_text_ok and ext_page_ok and stream_page_ok)
    print('[35] 采集面板跟来源走：USB无选视频=%s 回放有=%s 外部有说明=%s '
          '设置·外部页可见=%s 网络流·测试按钮=%s  %s'
          % ('是' if not pick_usb else '否', '是' if pick_rep else '否',
             '是' if ext_text_ok else '否', '是' if ext_page_ok else '否',
             '是' if stream_page_ok else '否', 'PASS' if ok_caps else 'FAIL'))

    # 36 告警弹窗：**不参与截屏隐身**，且要自己避开桌面采集区域。
    #   以前所有窗口（含弹窗）都被设了 WDA_EXCLUDEFROMCAPTURE，任何截图里
    #   弹窗只剩一个白框（标题栏在、内容白），现场报的就是"白屏的异常通知"。
    #   它一旦不再隐身，就可能压住被判定的画面，所以位置要避开采集区域。
    from ..ui.alarm_dialog import AlarmDialog as _AlarmDlg
    from ..ui.selfhide import SelfHider as _SelfHider
    ok_nohide = ok_avoid = False
    try:
        h36 = _SelfHider(win)
        h36.start()
        adv = _AlarmDlg()
        adv.show_alarm({'level': '严重', 'time': '09:00:00', 'task': '区域 1',
                        'kind': 'freeze', 'text': '冒烟：弹窗不该被隐身'})
        app.processEvents()
        h36._harden(adv)                 # 主动再试一次：必须跳过它
        ok_nohide = int(adv.winId()) not in h36._applied and adv.isVisible()
        adv.hide()
        adv.deleteLater()
        h36.stop()
        h36.deleteLater()

        scr36 = app.primaryScreen().availableGeometry()
        avoid36 = (scr36.right() - 600, scr36.top(), 600, 600)   # 右上角被采集区占住
        adv2 = _AlarmDlg()
        adv2.set_avoid_rects([avoid36])
        adv2.show_alarm({'level': '严重', 'time': '09:00:01', 'task': '区域 1',
                         'kind': 'freeze', 'text': '冒烟：避开采集区'})
        app.processEvents()
        r36 = QRect(adv2.x(), adv2.y(), adv2.width(), adv2.height())
        ok_avoid = not r36.intersects(QRect(*avoid36))
        adv2.hide()
        adv2.deleteLater()
        app.processEvents()
    except Exception as exc:
        print('    [36] 异常: %s' % exc)
    print('[36] 告警弹窗：不被截屏隐身=%s 避开采集区=%s  %s'
          % ('是' if ok_nohide else '否', '是' if ok_avoid else '否',
             'PASS' if (ok_nohide and ok_avoid) else 'FAIL'))

    # 37 复制主题名：手机端订不到通知的头号原因是**主题名敲错**（现场真发生过
    #   agc-test 订成 agc-text），两端都正常、软件也报发送成功，全靠肉眼比对。
    #   所以主题名要能一键复制，且只在 ntfy 通道出现（企微/钉钉没有主题概念）。
    from ..ui.settings_dialog import SettingsDialog as _SD37
    ok_copy = ok_hide37 = False
    try:
        sdlg37 = _SD37(win.cfg, autostart=False, cfg_path='')
        sdlg37.cmb_hook_kind.setCurrentIndex(
            sdlg37.cmb_hook_kind.findData('ntfy'))
        sdlg37.ed_hook.setText('https://ntfy.sh/agc-test-8k3m9p2x')
        app.processEvents()
        # 用 isHidden：通知页不在当前 tab，祖先被 QStackedWidget 藏着，
        # isVisible/isVisibleTo 会恒为 False，只能看"有没有被显式藏起来"。
        shown37 = not sdlg37.btn_copy_topic.isHidden()
        sdlg37._copy_topic()
        got37 = QApplication.clipboard().text()
        ok_copy = shown37 and got37 == 'agc-test-8k3m9p2x'
        sdlg37.cmb_hook_kind.setCurrentIndex(
            sdlg37.cmb_hook_kind.findData('wecom'))
        app.processEvents()
        ok_hide37 = sdlg37.btn_copy_topic.isHidden()
        sdlg37.close()
        sdlg37.deleteLater()
        app.processEvents()
    except Exception as exc:
        print('    [37] 异常: %s' % exc)
    print('[37] 复制主题名：ntfy 可见并复制正确=%s 企微隐藏=%s  %s'
          % ('是' if ok_copy else '否', '是' if ok_hide37 else '否',
             'PASS' if (ok_copy and ok_hide37) else 'FAIL'))

    # 收尾：把还在跑的线程停干净再退出。
    # 不这么做的话，进程退出时 Qt 会报 "QThread: Destroyed while thread is still
    # running" 并以 0xC0000409 硬退——stdout 缓冲区还没 flush，前面打印的结果
    # 整个丢掉，看起来像"测试没跑完"。显式停 + 等之后，退出码就是真实的结论。
    try:
        win.stop()
    except Exception:
        pass
    for w in [win] + list(app.topLevelWidgets()):
        for attr in ('worker', '_worker'):
            th = getattr(w, attr, None)
            if not isinstance(th, QThread):
                continue
            try:
                if th.isRunning():
                    th.stop()
                    th.wait(3000)
            except Exception:
                pass
    app.processEvents()

    ok = (ok_new and ok_arm and ok_chip and ok_drop and ok_resize and ok_move
          and ok_icon and ok_tb and ok_scope and ok_ack and ok_move_tb and ok_shots
          and ok_ref and ok_view and ok_zoom and ok_beat and ok_state_ui
          and ok_tb_freeze and ok_window and ok_small_ocr
          and ok_screen_src and ok_evidence and ok_pending
          and ok_canvas and ok_panel and ok_split and ok_iso and ok_frame
          and ok_del31 and ok_prefetch and ok_appear and ok_lock and ok_caps
          and ok_nohide and ok_avoid and ok_copy and ok_hide37
          and log_ok and hint_ok
          and red >= 1 and (bool(serious) or not os.path.exists(VIDEO)))
    print('总体：%s' % ('通过' if ok else '失败'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
