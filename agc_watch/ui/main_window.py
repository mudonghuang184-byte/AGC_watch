# -*- coding: utf-8 -*-
"""主窗口：任务列表 + 画面预览 + 选中任务详情 + 日志。

布局参照现场在用的盯屏软件：顶部是一排操作按钮和状态徽标，下面一列"监控任务"，
每行一个区域、各自启停与配置；左侧画面预览，右侧是选中任务的实时指标；
底部是日志，异常行整行标红。

设置项全部收进"全局设置"弹窗（ui/settings_dialog.py），主界面不再摊参数。
"""

import copy
import os
import time
import weakref
from collections import deque
from itertools import islice

import cv2
import numpy as np
from PySide6.QtCore import QRect, QSize, Qt, QTimer
from PySide6.QtGui import (QAction, QColor, QFont, QImage, QKeySequence,
                            QPixmap, QShortcut)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox,
                               QComboBox, QDialog, QFileDialog, QFormLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QMainWindow, QMenu, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QScrollArea,
                               QSizePolicy, QSlider, QSplitter, QStackedWidget,
                               QSystemTrayIcon, QTableWidget, QTableWidgetItem,
                               QToolButton, QVBoxLayout, QWidget)

from .. import evidence
from ..alarm import ledger
from ..alarm.notify import Notifier
from ..config import (CHECK_ORDER, FREEZE_MIN_D, KIND_FREEZE, KIND_NAMES,
                      KIND_STATE, KIND_TEXT, SCOPE_DESK, SCOPE_VIDEO,
                      active_tasks, checks_on, current_scope, default_checks,
                      load_config,
                      make_task, next_region_id, next_task_id,
                      region_tasks, save_config, screen_regions,
                      task_by_id, task_scope, tasks_of, validate)
from ..source import create_source
from ..source.replay import ReplaySource
from ..store import EventStore, clock_reference
from . import (CHECK_SHORT, KIND_LABELS, LEVEL_STYLE, QSS, badge_style,
               verdict_style)
from .alarm_dialog import AlarmDialog
from .icon import app_icon, tool_icon, tray_icon
from .imaging import AspectBox
from .prefetch import FramePrefetch, supports as can_prefetch
from .preview import PreviewWidget
from .region_wall import RegionWall
from .screen_frame import ScreenFrames
from .selfhide import SelfHider, supported as hide_supported
from .widgets import ElidedLabel
from .settings_dialog import SettingsDialog
from .shots_dialog import ShotsDialog
from .side_panel import SidePanel
from .task_dialog import TaskDialog
from .task_row import TaskRow
from .test_dialog import TestDialog
from .worker import MonitorWorker, to_qimage
from .zoom_wall import ZoomWall


def _screen_target(sc):
    if sc.get('mode') == 'window':
        return ('window', sc.get('hwnd'), sc.get('pid'), sc.get('title'))
    return ('display', sc.get('index'))


def _capture_key(src):
    kind = src['type']
    params = src[kind]
    if kind == 'screen':
        return kind, _screen_target(params), params['mode'], params['interval']
    return kind, params


def _disable_moved_tasks(cfg, old_screen):
    screen = cfg['source']['screen']
    moved = _screen_target(screen) != _screen_target(old_screen)
    display_changed = screen['index'] != old_screen['index']
    count = 0
    for task in tasks_of(cfg, SCOPE_DESK):
        invalid = display_changed if task.get('region') else moved
        if invalid and task.get('enabled', True):
            task['enabled'] = False
            count += 1
    return count


# 日志表列。模式不单独占一列：这一栏只有 300 多像素宽，多一列就会把
# "说明"压成"状…"。改成把模式写成任务列的前缀（"桌面 · AGC 主画面"），
# 落盘日志里仍是独立的第 6 列，两者都能查。
LOG_COL_TIME, LOG_COL_LEVEL, LOG_COL_TASK, LOG_COL_TEXT, LOG_COL_ACK = range(5)

SCOPE_TEXT = {SCOPE_VIDEO: '视频', SCOPE_DESK: '桌面'}

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CFG_PATH = os.path.join(ROOT, 'agc_config.json')


class ConfigLoadError(ValueError):
    """不能安全载入现场配置，禁止启动监测或回写默认值。"""


class MainWindow(QMainWindow):
    def __init__(self, cfg_path=None):
        super(MainWindow, self).__init__()
        self.cfg_path = cfg_path or CFG_PATH
        self.setWindowTitle('AGC 盯屏守护')
        self._apply_default_geometry()
        self.setStyleSheet(QSS)
        self.setWindowIcon(app_icon())

        self.cfg = self._load_cfg()
        self.worker = None
        self._stopping = self._exiting = False
        self._worker_events = deque()
        self._source_offline = False
        self.source = None
        self.rows = {}
        self.history = {}
        self._verdicts = {}
        self.selected = None
        self._last_qimage = None
        self._start_ts = None
        self._banner_timer = QTimer(self)
        self._banner_timer.setSingleShot(True)
        self._banner_timer.timeout.connect(lambda: self.banner.hide())
        self._tick = QTimer(self)
        self._tick.setInterval(1000)
        self._tick.timeout.connect(self._refresh_badge)

        self.notifier = Notifier(self.cfg)
        # 弹窗不挂父窗口：主窗口缩在托盘时子窗口会跟着隐藏，那样报警就看不见了
        self.alarm_dlg = AlarmDialog()
        self.alarm_dlg.confirmed.connect(self._on_alarm_acked)
        self.alarm_dlg.showHistory.connect(self._focus_pending)
        self._acked = set()      # 已确认但未恢复的轮次，不再重复弹窗
        self._pending = {}
        self._recent = deque(maxlen=500)   # 显示上限与未确认清单相互独立
        self._log_incomplete = False
        self._judge_rows = {}     # task_id -> 判定播报表里的行号
        self._test_dlg = None
        self._shots_dlg = None
        self._storage_clock = clock_reference()  # 保存设置更换目录时也不能重置校时保护
        self.event_store = self._make_store()
        self._ready = False       # 界面构造期间的控件回调不落盘

        # 桌面上的可移动虚线框（框选完留着，拖一拖就能改区域）
        self.frames = ScreenFrames(self)
        self.frames.moved.connect(self._on_region_dragged)
        self.frames.removeRequested.connect(self._remove_region)
        self.frames.picked.connect(self._on_frame_picked)

        # 抓屏时把自己"隐身"：本软件窗口压在监视区域上也不进画面（见 selfhide.py）
        self.hider = SelfHider(self)
        self._hide_warned = False

        # 还没开始监测时先抓一帧显示：框选任务必须"先看到画面"才拖得出框
        # （见 prefetch.py 的说明）。只在 USB / 视频文件 / 网络流三种模式用。
        self._prefetch = FramePrefetch(self)
        self._prefetch.grabbed.connect(self._on_prefetch)
        self._arm_after_prefetch = False   # 预取到画面后自动进"框选待命"

        self._build_ui()
        self._build_tray()
        self._sized_once = False
        self._restore_view()      # 恢复上次停在哪一页、任务列表收没收
        self.refresh_tasks()
        mine = active_tasks(self.cfg)
        if mine:
            self.select_task(mine[0]['id'])
        self._refresh_badge()
        self._load_today_log()
        # 不随监测启停，缩到托盘且整日无事件也检查日切。首轮让出窗口构造。
        self._maintenance_timer = QTimer(self)
        self._maintenance_timer.setSingleShot(True)
        self._maintenance_timer.timeout.connect(self._maintain_store)
        self._maintenance_timer.start(0)
        self._refresh_capture_panel()
        # 恢复上次的锁定状态：锁是"我现在不要改它"，重启不该悄悄解开。
        # quiet=True：启动时别弹"已锁定"的提示，安静恢复就好。
        self._apply_lock(bool((self.cfg.get('window') or {}).get('locked', False)),
                         persist=False, quiet=True)
        self._ready = True        # 恢复视图和锁定状态时也不能触发偏好保存
        # 分隔器的初值要等 QSS 生效、布局跑完一遍才算得准，推到第一拍再定。
        QTimer.singleShot(0, self._apply_metrics)
        # 视频类采集方式一进界面就先抓一帧：先看到画面，才谈得上框选任务。
        # 推迟一拍是为了避开窗口还没显示时去开摄像头（有些驱动会直接失败）。
        QTimer.singleShot(600, self._auto_preview)

    # ------------------------------------------------------------------
    def _make_store(self):
        st = self.cfg.get('store') or {}
        return EventStore(ROOT, clock=self._storage_clock,
                          log_dir=st.get('log_dir', 'logs'),
                          keep_days=int(st.get('keep_days', 30) or 30),
                          snap_dir=st.get('dir', 'events'))

    # ------------------------------------------------------------------
    def _apply_default_geometry(self):
        """按屏幕可用区定窗口尺寸：标准 1280×980，小屏自动收，不超出屏幕。

        760 高是上一版的取值，那时下方还没有"任务与判定"面板；现在判断信息常驻
        在画面下面，760 高只够给画面留 110 像素——盯屏看不出东西。1080p 屏上取
        980（可用区通常 1040 上下），画面区能到 240 上下；1366×768 的巡检机仍按
        可用区收缩到 720 左右，判定表和日志表会自动各退回 1~2 行，不会把画面挤没。
        """
        base_w, base_h = 1280, 980
        scr = QApplication.primaryScreen()
        if scr is None:
            self.resize(base_w, base_h)
            self.setMinimumSize(1000, 620)
            return
        av = scr.availableGeometry()
        w = min(base_w, max(1000, av.width() - 32))
        h = min(base_h, max(620, av.height() - 48))
        self.resize(w, h)
        self.move(av.left() + (av.width() - w) // 2,
                  av.top() + max(0, (av.height() - h) // 2))
        self.setMinimumSize(1000, 620)

    # ------------------------------------------------------------------
    def _load_cfg(self):
        existed = os.path.exists(self.cfg_path)
        try:
            cfg = load_config(self.cfg_path)
            if not existed:
                save_config(cfg, self.cfg_path)
        except (OSError, ValueError) as exc:
            raise ConfigLoadError(
                '无法载入配置，监测未启动，原文件未被覆盖。\n%s\n%s\n\n'
                '请检查文件占用、目录权限和磁盘空间。若配置损坏，请保留原件并联系维护人员。'
                '如同目录有 %s.bak 备份，请先核对再恢复，修复后重启。'
                % (self.cfg_path, exc, os.path.basename(self.cfg_path))) from exc
        return cfg

    def _save_cfg(self):
        try:
            ok, errors = validate(self.cfg)
            if not ok:
                QMessageBox.warning(self, '配置不合法', '\n'.join(errors))
                return False
            save_config(self.cfg, self.cfg_path)
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, '配置未保存',
                                '原文件未被覆盖。请检查配置、文件占用、目录权限和磁盘空间后重试。'
                                '\n%s\n%s' % (self.cfg_path, exc))
            return False
        return True

    def _push_config(self):
        if self.worker is not None and self.worker.isRunning():
            # 只把当前这套任务交给判据。另一套的坐标属于另一个坐标系
            # （视频画面 vs 整屏），混着跑等于拿视频的框去卡桌面像素。
            cfg = dict(self.cfg)
            cfg['tasks'] = active_tasks(self.cfg)
            self.worker.update_config(cfg)

    # ==================================================================
    # 界面搭建
    # ==================================================================
    def _build_ui(self):
        """工具栏只放"每个模式都要用"的动作；模式专属设置全在右侧面板里。

        判据：一个按钮如果跟当前采集方式无关（比如桌面模式下点"框选新任务"
        其实没东西可框），它就不该常驻在工具栏上——那是把"选择"的负担
        提前摊给了用户。所以这里只留开始/停止、批量启停、截图、设置、
        视图宽度这几项，其余按模式出现在右侧。
        """
        tb = self.addToolBar('主工具栏')
        tb.setMovable(False)
        tb.setIconSize(QSize(16, 16))

        self.btn_start = QPushButton(tool_icon('play'), '开始监测')
        self.btn_start.setObjectName('primary')
        self.btn_start.clicked.connect(self.start)
        tb.addWidget(self.btn_start)

        self.btn_stop = QPushButton(tool_icon('square'), '停止')
        self.btn_stop.clicked.connect(self.stop)
        self.btn_stop.setEnabled(False)
        tb.addWidget(self.btn_stop)

        tb.addSeparator()

        self.btn_all_on = QPushButton('全部启用')
        self.btn_all_on.clicked.connect(lambda: self._set_all_enabled(True))
        tb.addWidget(self.btn_all_on)

        self.btn_all_off = QPushButton('全部停用')
        self.btn_all_off.clicked.connect(lambda: self._set_all_enabled(False))
        tb.addWidget(self.btn_all_off)

        tb.addSeparator()

        self.btn_test = QPushButton(tool_icon('flask-conical'), '测试台')
        self.btn_test.setToolTip('用内置模拟画面验证判据，不影响正式监测')
        self.btn_test.clicked.connect(self.open_testbench)
        tb.addWidget(self.btn_test)

        self.btn_shots = QPushButton(tool_icon('images'), '报警截图')
        self.btn_shots.setToolTip('查看、打开或删除报警现场截图')
        self.btn_shots.clicked.connect(self.open_shots)
        tb.addWidget(self.btn_shots)

        self.btn_settings = QPushButton(tool_icon('settings-2'), '设置')
        self.btn_settings.setToolTip('采集来源、判据参数、通知、系统（全局）')
        self.btn_settings.clicked.connect(self.open_settings)
        tb.addWidget(self.btn_settings)
        self._compact_tools = (self.btn_test, self.btn_shots, self.btn_settings)
        for btn in self._compact_tools:
            btn.setAccessibleName(btn.text())

        # 桌面上的虚线边框：只在"多块区域"模式里存在（别的模式的框是软件里
        # 画的，不在桌面上）。它原来是侧栏"采集"里的一个勾选框，侧栏一收就
        # 找不到了，这里再给一个常驻按钮，两处状态互相同步。
        self.btn_frames = QPushButton('隐藏边框')
        self.btn_frames.setObjectName('flat')
        self.btn_frames.setCheckable(True)
        self.btn_frames.setChecked(True)
        self.btn_frames.setToolTip('在桌面上显示/隐藏区域的虚线边框（不影响监测）')
        self.btn_frames.toggled.connect(self._on_frames_toggled)
        self.act_frames = tb.addWidget(self.btn_frames)
        self.act_frames.setVisible(False)      # 只有桌面多块区域模式才出现

        # 锁定：值班时最怕"手一抖"——拖一下边框、误拖空白处、右键删一块，
        # 盯了几天的区域配置就变了。锁上之后位置与大小都改不了（所有模式通用），
        # 要改再点一下解锁。状态落盘，重启后保持上次的选择。
        self.btn_lock = QPushButton(tool_icon('lock-keyhole'), '锁定')
        self.btn_lock.setObjectName('flat')
        self.btn_lock.setCheckable(True)
        self.btn_lock.setToolTip('锁定所有区域的位置与大小：'
                                 '锁定后不能框选、拖动、缩放、删除')
        self.btn_lock.toggled.connect(self._apply_lock)
        tb.addWidget(self.btn_lock)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        tb.addWidget(spacer)

        self.btn_panel = QPushButton(tool_icon('panel-right'), '')
        self.btn_panel.setAccessibleName('显示或收起侧栏')
        self.btn_panel.setCheckable(True)
        self.btn_panel.setChecked(True)
        self.btn_panel.setObjectName('flat')
        self.btn_panel.setToolTip('显示/收起右侧设置面板，收起后画面变宽（Ctrl+B）')
        self.btn_panel.toggled.connect(self._set_panel_visible)
        tb.addWidget(self.btn_panel)

        self.btn_hide_tasks = QPushButton(tool_icon('list-collapse'), '')
        self.btn_hide_tasks.setAccessibleName('隐藏任务')
        self.btn_hide_tasks.setObjectName('flat')
        self.btn_hide_tasks.setCheckable(True)
        self.btn_hide_tasks.setToolTip('收起任务列表，画面自动占满（Ctrl+H）')
        self.btn_hide_tasks.toggled.connect(self._set_tasks_hidden)
        # 记住这个 action：工具栏里的控件要靠 action 才能可靠地整块隐藏，
        # 直接 widget.setVisible(False) 在 QToolBar 里会留下一条空槽。
        self.act_hide_tasks = tb.addWidget(self.btn_hide_tasks)

        self.badge = QLabel('● 未运行')
        self.badge.setObjectName('runState')
        tb.addWidget(self.badge)

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)

        self.banner = QLabel()
        self.banner.setVisible(False)
        self.banner.setStyleSheet(
            'background:#FDEDED;color:#A32D2D;border:1px solid #F3C4C4;'
            'border-radius:10px;padding:10px 14px;font-weight:500;')
        root.addWidget(self.banner)

        root.addWidget(self._build_page(), 1)
        self.setCentralWidget(central)

        QShortcut(QKeySequence('Ctrl+H'), self,
                  activated=self.btn_hide_tasks.toggle)
        QShortcut(QKeySequence('Ctrl+B'), self, activated=self.btn_panel.toggle)
        QShortcut(QKeySequence('Ctrl+1'), self,
                  activated=lambda: self._set_view('overview'))
        QShortcut(QKeySequence('Ctrl+2'), self,
                  activated=lambda: self._set_view('zoom'))
        # 空格切换回放播放/暂停：只在回放模式生效，实时采集按空格不该有反应
        self._sc_space = QShortcut(QKeySequence(Qt.Key_Space), self)
        self._sc_space.activated.connect(self._on_space)
        self._sc_space.setContext(Qt.ApplicationShortcut)

        self.status_left = QLabel('状态：未开始')
        self.status_left.setIndent(8)
        self.status_right = QLabel('采集：—')
        self.status_right.setIndent(8)
        # 外部通知（手机/群机器人）的实际发送结果。以前发失败只写在通知模块的
        # 一个变量里，界面上什么都看不到：现场"手机一直没响"，却查不出是地址
        # 填错、类型选错还是网络不通。这里常驻一行，失败就变红并在日志留痕。
        self.status_notify = QLabel('')
        self.status_notify.setToolTip('外部通知的发送情况（点「设置 → 通知」配置）')
        self.statusBar().addWidget(self.status_left)
        self.status_maintenance = QLabel()
        self.status_maintenance.setStyleSheet('color:#B3261E;')
        self.statusBar().addPermanentWidget(self.status_maintenance)
        self.statusBar().addPermanentWidget(self.status_notify)
        self.statusBar().addPermanentWidget(self.status_right)
        self._notify_seen = (0, '', 0)
        self._notify_warn_ts = 0.0
        self._notify_timer = QTimer(self)
        self._notify_timer.setInterval(3000)
        self._notify_timer.timeout.connect(self._watch_notify)
        self._notify_timer.start()
        self._refresh_notify_status()

    # ------------------------------------------------------------------
    def _refresh_notify_status(self):
        """状态栏那格"外部通知"：未配置 / 已发 N 条 / 失败原因。"""
        wh = self.notifier.webhook
        if not wh.enabled():
            self.status_notify.setText('外部通知：未配置')
            self.status_notify.setStyleSheet('color:#52677A;')
        elif wh.last_error:
            self.status_notify.setText('外部通知：失败（%s）' % wh.last_error[:46])
            self.status_notify.setStyleSheet('color:#D24B4A;font-weight:600;')
        else:
            self.status_notify.setText('外部通知：已发 %d 条' % wh.sent)
            self.status_notify.setStyleSheet(
                'color:#2E9E5B;' if wh.sent else 'color:#8A8F98;')

    def _watch_notify(self):
        """盯一眼外部通知的发送结果：失败要在界面上看得见。

        发送在独立线程里，异常只落在 webhook.last_error 上——不在这里捞出来，
        现场就是"手机一直不响，软件一声不吭"。同一类错误 60 秒内只提示一次，
        免得网络断了以后日志被刷爆。
        """
        try:
            wh = self.notifier.webhook
            stats = wh.stats()
            now = (stats['sent'], stats['last_error'], stats['failed'] + stats['rejected'])
            if now == self._notify_seen:
                return
            old_err, old_count = self._notify_seen[1:]
            self._notify_seen = now
            self._refresh_notify_status()
            if now[2] > old_count or (now[1] and now[1] != old_err):
                text = '外部通知失败或未入队共 %d 条：%s，请核对通知设置' % (now[2], now[1])
                self._record({'time': time.strftime('%H:%M:%S'), 'level': '警告',
                              'task': '外部通知', 'shot': '', 'text': text[:180]})
                if time.monotonic() - self._notify_warn_ts > 60:
                    self._notify_warn_ts = time.monotonic()
                    self._banner(text[:150], warn=True)
        except OSError:
            self.status_notify.setText('通知状态记录失败，请检查日志目录')

    def _desk_region_rects(self):
        """桌面采集区域在屏幕上的实际矩形（全局坐标）。

        ROI 存的是 0~1 的整屏比例，乘屏幕几何就是真实位置。告警弹窗不再
        设"截屏隐身"（它必须能被看见、被截图），所以要先知道不能压住哪儿。
        """
        try:
            if current_scope(self.cfg) != SCOPE_DESK:
                return []
            scr = QApplication.primaryScreen()
            if scr is None:
                return []
            g = scr.geometry()
            out = []
            for t in active_tasks(self.cfg):
                if not t.get('enabled', True):
                    continue
                regs = t.get('regions') or []
                if not regs and t.get('rect'):
                    regs = [{'rect': t.get('rect')}]
                for reg in regs:
                    rect = reg.get('rect') if isinstance(reg, dict) else reg
                    if not rect or len(rect) < 4:
                        continue
                    x, y, w, h = [float(v) for v in rect[:4]]
                    out.append((int(g.left() + x * g.width()),
                                int(g.top() + y * g.height()),
                                max(1, int(w * g.width())),
                                max(1, int(h * g.height()))))
            return out
        except Exception:
            return []

    def _build_page(self):
        """主页面：任务清单 + 画面（右侧接设置面板）+ 底部三栏。

        两处用分隔器而不是写死高度：
        · 纵向：画面与底栏之间可以拖，盯画面时把底栏压小、要翻日志时拉大；
        · 横向：日志 / 判定 / 区域文字三块之间可以拖，谁的列多就给谁宽。
        上一版是把底栏高度"钉死"在某一像素值上的——那是为了避免 QPlainTextEdit
        的 sizeHint 把底栏撑到 255 像素，但代价是用户不能自己调。现在用
        setSizes 给一个合理初值，同时允许拖动，两个目标都能满足。
        """
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        self.task_box = self._build_task_box()
        self.pic_area = self._build_pic_area()
        self.bottom = self._build_bottom()

        self.v_split = QSplitter(Qt.Vertical)
        self.v_split.setChildrenCollapsible(False)
        self.v_split.setHandleWidth(6)
        self.v_split.addWidget(self.pic_area)
        self.v_split.addWidget(self.bottom)
        self.v_split.setStretchFactor(0, 1)
        self.v_split.setStretchFactor(1, 0)

        lay.addWidget(self.task_box, 0)
        lay.addWidget(self.v_split, 1)
        return page

    def _build_bottom(self):
        """底部三栏：日志（左）/ 任务与判定（中）/ 区域文字（右）。"""
        self.h_split = QSplitter(Qt.Horizontal)
        self.h_split.setChildrenCollapsible(False)
        self.h_split.setHandleWidth(6)
        self.log_box = self._build_log_box()
        self.judge_panel = self._build_judge_panel()
        self.text_box = self._build_text_box()
        # 最小宽度要显式给：三块里"任务与判定"的表头最宽（任务/判据/时刻/结果
        # 四列），不给下限时分割器会把它压到两百多像素，结果列直接被裁掉。
        # 日志栏给到 400：它要放"时间/级别/任务/说明/确认"五列，
        # 320 宽时说明列只剩 60 px，只能显出"数据卡死…"这一截。
        for w, mw in ((self.log_box, 404), (self.judge_panel, 360),
                      (self.text_box, 168)):
            w.setMinimumHeight(96)
            w.setMinimumWidth(mw)
            self.h_split.addWidget(w)
        self.h_split.setStretchFactor(0, 42)
        self.h_split.setStretchFactor(1, 36)
        self.h_split.setStretchFactor(2, 22)
        return self.h_split

    # ------------------------------------------------------------------
    def _build_pic_area(self):
        """画面区（左侧 16:9 舞台 + 下播放条）与右侧设置面板。

        面板和画面之间用横向分隔器：宽度可以拖，也可以整块收起
        （工具栏"侧栏"或面板右上角 »）。收起后舞台按 16:9 立刻长大一圈。
        """
        box = QWidget()
        lay = QVBoxLayout(box)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)

        self.pic_stack = QStackedWidget()

        self.preview = PreviewWidget()
        self.preview.roiCreated.connect(self._on_roi_created)
        self.preview.roiChanged.connect(self._on_roi_changed)
        self.preview.roiDeleted.connect(self._on_roi_deleted)
        self.preview.roiSelected.connect(self.select_task)
        self.preview.roiActivated.connect(self.configure_task)
        self.preview.armedChanged.connect(self._on_armed_changed)
        self.pic_stack.addWidget(self.preview)

        self.wall = ZoomWall()
        self.wall.picked.connect(self.select_task)
        self.wall.configure.connect(self.configure_task)
        self.pic_stack.addWidget(self.wall)

        # 区域分屏：桌面"多块区域"模式的主视图。框了几块就摆几块原生画面，
        # 每块是一个任务，不需要在画面上再框一次（见 ui/region_wall.py）。
        self.tiles = RegionWall()
        self.tiles.picked.connect(self.select_task)
        self.tiles.activated.connect(self.configure_task)
        self.pic_stack.addWidget(self.tiles)

        # 16:9 舞台：整幅画面与分块放大都摆进同一个 16:9 的盒子里，居中、尽量大。
        # 盒子只吃"剩余空间"，所以任务清单一收起，画面立刻按 16:9 长大一圈。
        self.stage = AspectBox()
        self.stage.setObjectName('monitorStage')
        self.stage.setAttribute(Qt.WA_StyledBackground)
        self.stage.set_child(self.pic_stack)

        self.playbar = self._build_playbar()
        self.playbar.setVisible(False)      # 只有回放模式才显示

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(4)
        ll.addWidget(self.stage, 1)
        ll.addWidget(self.playbar, 0)

        self.panel = SidePanel()
        self._wire_panel()

        self.pic_split = QSplitter(Qt.Horizontal)
        self.pic_split.setChildrenCollapsible(False)
        self.pic_split.setHandleWidth(6)
        self.pic_split.addWidget(left)
        self.pic_split.addWidget(self.panel)
        self.pic_split.setStretchFactor(0, 1)
        self.pic_split.setStretchFactor(1, 0)
        self.pic_split.setSizes([900, 300])
        lay.addWidget(self.pic_split, 1)

        # 面板里的放大参数沿用原来的控件名与槽，避免"两套设置各改一份"
        self.wall_bar = self.panel.w_zoom
        self.cmb_cols = self.panel.cmb_cols
        self.sld_zoom = self.panel.sld_zoom
        self.ck_only_bad = self.panel.ck_only_bad
        self.ck_hide_off = self.panel.ck_hide_off
        self.lbl_zoom = self.panel.lbl_zoom
        self.btn_add = self.panel.btn_add
        self.panel.load_zoom(dict(self.cfg.get('window') or {}))
        self._on_zoom_layout()
        return box

    def _wire_panel(self):
        self.panel.pickRegions.connect(self._pick_regions)
        self.panel.removeRegion.connect(self._remove_region)
        self.panel.regionTasks.connect(self._rebuild_region_tasks)
        self.panel.pickTask.connect(self._hint_add)
        self.panel.pickVideo.connect(self._pick_replay_video)
        self.panel.captureChanged.connect(self._on_capture_changed)
        self.panel.viewChanged.connect(self._set_view)
        self.panel.framesToggled.connect(self._on_frames_toggled)
        self.panel.zoomChanged.connect(self._on_zoom_layout)
        self.panel.openSettings.connect(self.open_settings)
        self.panel.collapse.connect(lambda: self.btn_panel.setChecked(False))

    # ------------------------------------------------------------------
    def _build_judge_panel(self):
        """画面下方的判定信息：左"任务与判定"，右"框内文字"。

        每到判定时间点刷新一次（无异常就写"无异常"），只在内存里，不落盘；
        异常走日志。区域文字另起一栏，见 _build_text_box()。
        """
        # ---- 选中任务 + 判定播报 ----
        left = QGroupBox('任务与判定')
        left.setObjectName('section')
        left.setToolTip('每到判定时间点刷新一行；无异常也明确写"无异常"，只显示不落盘')
        ll = QVBoxLayout(left)
        ll.setContentsMargins(8, 2, 8, 6)
        ll.setSpacing(4)

        top = QHBoxLayout()
        top.setSpacing(6)
        self.lbl_name = ElidedLabel('—')
        self.lbl_name.setObjectName('sectionTitle')
        self.lbl_name.setMaximumWidth(100)
        self.lbl_kind = QLabel('')
        self.lbl_kind.setAlignment(Qt.AlignCenter)
        self.lbl_kind.setFixedHeight(20)
        self.lbl_kind.setStyleSheet('color:#40576B;')
        self.lbl_state = QLabel('—')
        self.lbl_state.setAlignment(Qt.AlignCenter)
        self.lbl_state.setFixedHeight(20)
        self.lbl_state.setStyleSheet(badge_style())
        top.addWidget(self.lbl_name, 2)
        top.addWidget(self.lbl_kind)
        top.addWidget(self.lbl_state)

        # 监测项摘要并在这同一行：单独占一行要多花 22 像素高度，而这一行只是
        # 复述"这块在监测什么"。这块面板要和底部另外两栏分宽度，只有四百多像素，
        # 所以按钮文案压到两个字（完整说法在 tooltip 里），把宽度留给摘要本身。
        self.lbl_scope = ElidedLabel('—')
        self.lbl_scope.setObjectName('scopeSummary')
        top.addWidget(self.lbl_scope, 3)

        self.btn_cfg_sel = QPushButton('配置')
        self.btn_cfg_sel.setObjectName('flat')
        self.btn_cfg_sel.setToolTip('打开这个任务的配置（双击画面上的区域也行）')
        self.btn_cfg_sel.clicked.connect(lambda: self.configure_task(self.selected))
        top.addWidget(self.btn_cfg_sel)
        self.btn_locate = QPushButton(tool_icon('locate-fixed'), '')
        self.btn_locate.setAccessibleName('定位任务')
        self.btn_locate.setObjectName('flat')
        self.btn_locate.setToolTip('在画面上高亮这块区域')
        self.btn_locate.clicked.connect(self._locate_selected)
        top.addWidget(self.btn_locate)
        ll.addLayout(top)

        self.tbl_judge = QTableWidget(0, 4)
        self.tbl_judge.setHorizontalHeaderLabels(['任务', '判据', '判定时刻', '结果'])
        self.tbl_judge.verticalHeader().setVisible(False)
        self.tbl_judge.verticalHeader().setDefaultSectionSize(28)
        self.tbl_judge.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl_judge.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_judge.setWordWrap(False)
        self.tbl_judge.setShowGrid(False)
        self.tbl_judge.setFocusPolicy(Qt.NoFocus)
        jh = self.tbl_judge.horizontalHeader()
        jh.setSectionResizeMode(0, QHeaderView.Interactive)
        self.tbl_judge.setColumnWidth(0, 90)
        jh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        jh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        jh.setSectionResizeMode(3, QHeaderView.Stretch)
        jh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.tbl_judge.cellClicked.connect(self._on_judge_clicked)
        self.tbl_judge.setMinimumHeight(64)
        ll.addWidget(self.tbl_judge, 1)

        bottom = QHBoxLayout()
        bottom.setSpacing(6)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(5)
        self.bar.setStyleSheet('QProgressBar{background:#F0F1F3;border:0;border-radius:3px;}'
                               'QProgressBar::chunk{background:#2E9E5B;border-radius:3px;}')
        bottom.addWidget(self.bar, 1)
        self.lbl_detail = ElidedLabel('选择一行任务查看实时指标')
        self.lbl_detail.setObjectName('hint')
        bottom.addWidget(self.lbl_detail, 2)
        ll.addLayout(bottom)

        # 不写死高度：底栏的尺寸由分隔器决定，用户可以自己拖（见 _apply_metrics）。
        # 写死像素那套只解决"QPlainTextEdit 的 sizeHint 把底栏撑到 255 像素"，
        # 代价是用户调不了；现在改成给初值 + 允许拖动。
        self.judge_panel = left
        self.judge_left = left
        left.setMinimumHeight(150)
        return left

    def _build_text_box(self):
        """区域文字：卡死判据顺手抽出来的那块画面写着什么。

        放在日志右边而不是判定面板右边，为的是把宽度让给判定表；960×544 的糊图
        上读不出的数字，在这里能直接看；文字没变，也反过来印证画面停住了。
        """
        box = QGroupBox('区域文字')
        box.setObjectName('section')
        box.setToolTip('卡死判据抽到的区域原文：读到什么就显示什么，只显示不落盘')
        rl = QVBoxLayout(box)
        rl.setContentsMargins(8, 2, 8, 8)
        rl.setSpacing(4)
        self.lbl_text_meta = ElidedLabel('等待采样…')
        self.lbl_text_meta.setMinimumHeight(26)
        self.lbl_text_meta.setObjectName('hint')
        rl.addWidget(self.lbl_text_meta)
        self.txt_snapshot = QPlainTextEdit()
        self.txt_snapshot.setReadOnly(True)
        self.txt_snapshot.setPlaceholderText('勾上"同时抽取文字"后显示原文')
        self.txt_snapshot.setStyleSheet(
            'QPlainTextEdit{background:#F8FAFC;border:1px solid #DCE4EB;'
            'border-radius:3px;color:#172B3C;padding:4px 6px;}')
        rl.addWidget(self.txt_snapshot, 1)
        return box

    def _apply_metrics(self):
        """给分隔器一个合理初值。

        只在窗口第一次显示后跑一次（以及极少数需要重算的时候）：分隔器的尺寸
        一旦由用户拖过，就不该再被程序改回去，否则"能拖"等于白搭。
        """
        if not getattr(self, 'v_split', None):
            return
        h = self.height()
        # 底栏初值：约 200 像素（三块里最高那块够露 3 行），其余全给画面。
        bottom_h = 208 if h >= 860 else (176 if h >= 720 else 150)
        total = max(320, self.v_split.height())
        self.v_split.setSizes([max(200, total - bottom_h), bottom_h])
        w = max(480, self.h_split.width())
        self.h_split.setSizes([int(w * 0.42), int(w * 0.36), int(w * 0.22)])

    def resizeEvent(self, ev):
        super(MainWindow, self).resizeEvent(ev)
        # 窄窗给采集异常提示、运行时长留位，收起次要工具的文字但保留图标。
        if getattr(self, '_ready', False):
            for btn in self._compact_tools:
                btn.setText('' if self.width() < 1120 else btn.accessibleName())
        if getattr(self, '_ready', False) and not getattr(self, '_sized_once', False):
            # 首次布局完成后定一次初值；之后交给用户拖。
            self._sized_once = True
            QTimer.singleShot(0, self._apply_metrics)

    def _on_judge_clicked(self, row, col):
        item = self.tbl_judge.item(row, 0)
        tid = item.data(Qt.UserRole) if item is not None else None
        if tid:
            self.select_task(tid)

    # ==================================================================
    # 视图切换 / 隐藏任务 / 画面放大
    # ==================================================================
    # 三个视图（pic_stack 的下标）：
    #   0 overview  整幅画面 + 区域框        —— 视频 / 整屏 / 指定窗口
    #   1 zoom      分块放大（细看某块）      —— 任何模式都能用
    #   2 tiles     区域分屏（一块一格）      —— 桌面多块区域模式的默认视图
    _VIEWS = {'overview': 0, 'zoom': 1, 'tiles': 2}

    def _is_zoom(self):
        return self.pic_stack.currentIndex() == 1

    def _is_tiles(self):
        return self.pic_stack.currentIndex() == 2

    def _context(self):
        """当前采集模式对应的界面语境（与右侧面板同一口径）。"""
        return self.panel.context_kind(self.cfg)

    def _view_for_context(self, want=None):
        """把"想显示的视图"对齐到当前模式：多块区域模式没有"整幅"可言。"""
        want = want or (self.cfg.get('window') or {}).get('view') or 'overview'
        regions = (self._context() == 'desk_regions')
        if regions:
            return want if want in ('zoom', 'tiles') else 'tiles'
        return want if want in ('overview', 'zoom') else 'overview'

    def _set_view(self, name):
        name = self._view_for_context(name)
        self.pic_stack.setCurrentIndex(self._VIEWS.get(name, 0))
        if getattr(self, 'panel', None) is not None:
            self.panel.set_view(name)
        if name == 'zoom':
            self.wall.set_tasks(active_tasks(self.cfg))
            self.wall.set_verdicts(self._verdicts)
            if self._last_qimage is not None:
                # 切过去要立刻有画面，不能等 130ms 的节流定时器
                self.wall.push_now(self._last_qimage)
            self.wall.set_selected(self.selected)
        elif name == 'tiles':
            self.tiles.set_tasks(active_tasks(self.cfg))
            self.tiles.set_verdicts(self._verdicts)
            if self._last_qimage is not None:
                self.tiles.push_now(self._last_qimage)
            self.tiles.set_selected(self.selected)
        elif self._last_qimage is not None:
            # 回到整幅时立刻给一帧，别让上一页的残影或空白停半秒
            self.preview.set_frame(self._last_qimage)
            self.preview.set_selected(self.selected)
        self.cfg.setdefault('window', {})['view'] = name
        self._persist_window()

    def _set_panel_visible(self, on):
        """收起/展开右侧设置面板（宽度全部让给画面）。"""
        if getattr(self, 'panel', None) is None:
            return
        self.panel.setVisible(bool(on))
        self.btn_panel.setText('侧栏' if on else '侧栏(已收)')
        self.cfg.setdefault('window', {})['side_panel'] = bool(on)
        if on:
            self.pic_split.setSizes([max(400, self.pic_split.width() - 300), 300])
        self._persist_window()

    def _persist_window(self):
        """窗口类偏好（当前视图、隐藏状态、放大页参数）改动后落盘。

        构造界面时会有一批控件回调触发，那时配置还没准备好，用 _ready 挡住，
        免得每次启动都给配置文件写一遍。
        """
        if getattr(self, '_ready', False):
            self._save_cfg()

    def _set_tasks_hidden(self, on):
        self.task_box.setVisible(not on)
        self.btn_hide_tasks.setAccessibleName('显示任务' if on else '隐藏任务')
        self.btn_hide_tasks.setToolTip(
            '监控画面已占满高度；再点一次恢复任务列表（Ctrl+H）' if on else
            '收起任务列表，监控画面自动占满剩余高度（Ctrl+H）')
        self.cfg.setdefault('window', {})['hide_tasks'] = bool(on)
        self._persist_window()

    def _on_zoom_layout(self, *_args):
        cols = int(self.cmb_cols.currentData() or 2)
        scale = self.sld_zoom.value()
        self.lbl_zoom.setText('%d%%' % scale)
        self.wall.set_columns(cols)
        self.wall.set_zoom(scale / 100.0)
        self.wall.set_filters(self.ck_only_bad.isChecked(),
                              self.ck_hide_off.isChecked())
        w = self.cfg.setdefault('window', {})
        w['zoom_cols'] = cols
        w['zoom_scale'] = scale
        w['zoom_only_bad'] = self.ck_only_bad.isChecked()
        w['zoom_hide_off'] = self.ck_hide_off.isChecked()
        self._persist_window()

    def _restore_view(self):
        """启动时恢复上次的视图、任务列表与侧栏状态（存在配置里，换机也能带去）。"""
        w = self.cfg.get('window') or {}
        if w.get('hide_tasks'):
            self.btn_hide_tasks.setChecked(True)
        if w.get('side_panel') is False:
            self.btn_panel.setChecked(False)
        self._set_view(self._view_for_context(w.get('view')))


    def _build_task_box(self):
        box = QGroupBox('监控任务')
        box.setObjectName('section')
        box.setToolTip('每个区域一行：可改名、可单独启停，双击行打开配置')
        lay = QVBoxLayout(box)
        lay.setContentsMargins(6, 2, 6, 6)
        lay.setSpacing(4)

        self.task_host = QWidget()
        self.task_lay = QVBoxLayout(self.task_host)
        self.task_lay.setContentsMargins(0, 0, 0, 0)
        self.task_lay.setSpacing(0)
        self.task_lay.addStretch(1)

        self.task_area = QScrollArea()
        self.task_area.setWidgetResizable(True)
        self.task_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.task_area.setWidget(self.task_host)
        self.task_host.setAutoFillBackground(False)
        self.empty_tasks = QLabel('当前来源暂无监控任务')
        self.empty_tasks.setObjectName('hint')
        self.empty_tasks.setMargin(4)
        lay.addWidget(self.empty_tasks)
        lay.addWidget(self.task_area)
        return box

    def _build_playbar(self):
        """回放播放条：播放/暂停 + 可拖动进度条 + 时间 + 倍速。

        只在回放模式出现（实时采集没有"总时长"这一说，显示进度条会误导）。
        拖动时用一个 _seeking 标记挡住 worker 回传的进度，否则手指还在拖、
        进度条却被回放线程的 t 覆盖回去，表现就是"越拖越回弹"。
        """
        bar = QWidget()
        bar.setObjectName('playbar')
        bar.setStyleSheet(
            'QWidget#playbar{background:#FFFFFF;border:1px solid #E5E7EB;'
            'border-radius:10px;}')
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(8, 5, 10, 5)
        lay.setSpacing(8)

        self.btn_play = QPushButton('暂停')
        self.btn_play.setObjectName('primary')
        self.btn_play.setFixedWidth(66)
        self.btn_play.setToolTip('播放 / 暂停（空格键也行）')
        self.btn_play.clicked.connect(self._toggle_play)
        lay.addWidget(self.btn_play)

        self.sld_play = QSlider(Qt.Horizontal)
        self.sld_play.setRange(0, 1000)     # 千分比，避免依赖总秒数
        self.sld_play.setSingleStep(1)
        self.sld_play.setPageStep(20)
        self.sld_play.setToolTip('拖动定位到任意时刻；拖动期间回放暂停，松手从该处继续')
        self.sld_play.sliderPressed.connect(self._on_play_pressed)
        self.sld_play.sliderMoved.connect(self._on_play_moved)
        self.sld_play.sliderReleased.connect(self._on_play_released)
        lay.addWidget(self.sld_play, 1)

        self.lbl_playtime = QLabel('00:00 / 00:00')
        self.lbl_playtime.setStyleSheet('color:#6B7280;')
        self.lbl_playtime.setMinimumWidth(96)
        self.lbl_playtime.setAlignment(Qt.AlignCenter)
        lay.addWidget(self.lbl_playtime)

        lay.addWidget(QLabel('倍速'))
        self.cmb_speed = QComboBox()
        for txt, val in (('0.5×', 0.5), ('1×', 1.0), ('2×', 2.0),
                         ('4×', 4.0), ('8×', 8.0)):
            self.cmb_speed.addItem(txt, val)
        self.cmb_speed.setFixedWidth(68)
        self.cmb_speed.setToolTip('回放速度；判定用的仍是虚拟时刻，调倍速不影响判定结果')
        self.cmb_speed.currentIndexChanged.connect(self._on_speed_changed)
        lay.addWidget(self.cmb_speed)
        return bar

    # ------------------------------------------------------------------
    def _replay_duration(self):
        return float(getattr(self, '_replay_dur', 0.0) or 0.0)

    def _on_space(self):
        """空格 = 播放/暂停。只对回放生效；实时采集时按空格不该有任何副作用。

        焦点在可编辑控件（改名输入框等）里时不抢，否则打空格会变成暂停。
        """
        w = QApplication.focusWidget()
        if w is not None and w.inherits('QLineEdit'):
            return
        if getattr(self, 'playbar', None) is None or not self.playbar.isVisible():
            return
        self._toggle_play()

    def _fmt_sec(self, s):
        s = max(0, int(round(float(s))))
        return '%02d:%02d' % (s // 60, s % 60)

    def _toggle_play(self):
        running = self.worker is not None and self.worker.isRunning()
        if not running:
            # 回放已自然结束：再点"播放"就从头重放，而不是按了没反应
            if getattr(self, '_replay_ended', False):
                self._replay_ended = False
                self.start()
            return
        paused = getattr(self, '_replay_paused', False)
        if paused:
            self.worker.replay_resume()
            self._replay_paused = False
            self.btn_play.setText('暂停')
        else:
            self.worker.replay_pause(True)
            self._replay_paused = True
            self.btn_play.setText('播放')


    def _on_speed_changed(self, *_args):
        if self.worker is not None and self.worker.isRunning():
            self.worker.replay_set_speed(
                float(self.cmb_speed.currentData() or 1.0))

    def _on_play_pressed(self):
        # 拖之前先暂停回放：一边拖一边推进会让"松手即跳"落点漂移
        self._seeking = True
        if self.worker is not None and self.worker.isRunning():
            self.worker.replay_pause(True)

    def _on_play_moved(self, val):
        dur = self._replay_duration()
        if dur > 0:
            self.lbl_playtime.setText('%s / %s'
                                      % (self._fmt_sec(dur * val / 1000.0),
                                         self._fmt_sec(dur)))

    def _on_play_released(self):
        dur = self._replay_duration()
        self._seeking = False
        if dur <= 0:
            return
        target = dur * self.sld_play.value() / 1000.0
        if self.worker is not None and self.worker.isRunning():
            self.worker.replay_seek(target)
            self._replay_paused = False
            self.btn_play.setText('暂停')
        elif getattr(self, '_replay_ended', False):
            # 回放已结束：先重开，等线程起来再定位到松手处
            self._replay_ended = False
            self._pending_seek = target
            self.start()

    def _on_replay_state(self, st):
        """worker 回传的播放进度：刷新进度条与时间标签。"""
        dur = float(st.get('dur') or 0.0)
        t = float(st.get('t') or 0.0)
        self._replay_dur = dur
        playing = bool(st.get('playing'))
        if not getattr(self, '_seeking', False):
            if dur > 0:
                pct = int(max(0, min(1000, round(t / dur * 1000.0))))
                self.sld_play.blockSignals(True)
                self.sld_play.setValue(pct)
                self.sld_play.blockSignals(False)
                self.lbl_playtime.setText('%s / %s'
                                          % (self._fmt_sec(t), self._fmt_sec(dur)))
            else:
                self.lbl_playtime.setText('%s / --:--' % self._fmt_sec(t))
        # 状态驱动按钮文案：回放自然结束、或被暂停时都要能正确显示
        self._replay_paused = not playing
        self.btn_play.setText('暂停' if playing else '播放')
        self.sld_play.setEnabled(dur > 0)

    def _build_log_box(self):
        """告警与日志：当天记录 + 未确认告警的确认入口。

        为什么把"确认"做在这里：弹窗点掉之后，未确认的告警不能就这么消失。
        现场要的是"当天还有哪几条没确认过"，而且这件事和翻日志是同一个动作，
        所以并到一张表里：最后一列就是确认状态，点一下即确认。
        确认会往日志里补一条"值班已确认：…"，重启后按日志能还原出未确认清单。
        """
        box = QGroupBox('告警与日志')
        box.setObjectName('section')
        box.setToolTip('最近记录；勾选“未确认”可查看留存日志中尚未确认的告警')
        lay = QVBoxLayout(box)
        lay.setContentsMargins(8, 2, 8, 8)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(6)
        self.lbl_pending = QLabel('')
        self.lbl_pending.setStyleSheet('color:#6B7280;')
        head.addWidget(self.lbl_pending)
        head.addStretch(1)
        self.ck_only_unacked = QCheckBox('未确认')
        self.ck_only_unacked.setToolTip('只看等着值班确认的告警')
        self.ck_only_unacked.toggled.connect(self._apply_log_filter)
        head.addWidget(self.ck_only_unacked)
        # 两个"确认"动作 + 两个"打开日志"动作各收进一个下拉。
        # 这一行只有四百来像素宽，四个按钮平铺会互相挤到显示不全（实测
        # "只看未确认"被压成"只看未"），而它们都不是每次都要点的。
        self.btn_confirm = QToolButton()
        self.btn_confirm.setText('确认')
        self.btn_confirm.setObjectName('flat')
        self.btn_confirm.setPopupMode(QToolButton.InstantPopup)
        self.btn_confirm.setToolTip('确认选中的告警 / 确认全部未确认告警')
        cmenu = QMenu(self.btn_confirm)
        self.btn_confirm_sel = cmenu.addAction('确认选中')
        self.btn_confirm_sel.triggered.connect(self._confirm_selected)
        self.btn_confirm_all = cmenu.addAction('确认全部')
        self.btn_confirm_all.triggered.connect(self._confirm_all)
        self.btn_confirm.setMenu(cmenu)
        head.addWidget(self.btn_confirm)
        self.btn_log_menu = QToolButton()
        self.btn_log_menu.setText('日志')
        self.btn_log_menu.setObjectName('flat')
        self.btn_log_menu.setPopupMode(QToolButton.InstantPopup)
        self.btn_log_menu.setToolTip('打开日志文件夹 / 打开今天的日志')
        menu = QMenu(self.btn_log_menu)
        act_dir = menu.addAction('打开日志文件夹')
        act_dir.triggered.connect(self._open_log_dir)
        act_today = menu.addAction('打开今天的日志')
        act_today.triggered.connect(self._open_today_log)
        self.btn_log_menu.setMenu(menu)
        head.addWidget(self.btn_log_menu)
        lay.addLayout(head)

        # 日志位置只放 tooltip：这一行宽度是拿画面宽度换的，
        # 一条长路径能把它撑到换行，得不偿失。
        self.lbl_log = QLabel('')
        self.lbl_log.setVisible(False)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(['时间', '级别', '任务', '说明',
                                              '确认'])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(LOG_COL_TIME, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(LOG_COL_LEVEL, QHeaderView.ResizeToContents)
        # 任务列固定宽度而不是按内容撑开：一个"新区域（已改名）"就能把它撑到
        # 一百六七，把"说明"挤成三个字。超出省略，完整名字在 tooltip 里。
        hh.setSectionResizeMode(LOG_COL_TASK, QHeaderView.Interactive)
        self.table.setColumnWidth(LOG_COL_TASK, 114)
        self.table.setTextElideMode(Qt.ElideRight)
        hh.setSectionResizeMode(LOG_COL_TEXT, QHeaderView.Stretch)
        hh.setSectionResizeMode(LOG_COL_ACK, QHeaderView.ResizeToContents)
        hh.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.setMinimumHeight(84)      # 高度交给底栏分隔器，不写死
        self.table.cellClicked.connect(self._on_log_clicked)
        self.table.cellDoubleClicked.connect(self._open_shot)
        lay.addWidget(self.table)
        return box

    # ------------------------------------------------------------------
    def _on_log_clicked(self, row, col):
        """点最后一列 = 确认这一条；点其它列不做事（双击仍可看截图）。"""
        if col != LOG_COL_ACK:
            return
        item = self.table.item(row, LOG_COL_TIME)
        key = item.data(Qt.UserRole) if item is not None else None
        if key:
            self._confirm_keys([key])

    def _build_tray(self):
        self.act_tray_start = QAction('开始监测', self)
        self.act_tray_start.triggered.connect(self.start)
        self.act_tray_stop = QAction('停止', self)
        self.act_tray_stop.triggered.connect(self.stop)
        self.act_tray_stop.setEnabled(False)

        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return
        # 托盘图标 = 应用图标 + 右下角状态点（原来只有一个纯色圆点，
        # 托盘里挤一堆图标时根本认不出是哪个程序）
        self.tray = QSystemTrayIcon(tray_icon('#8A8F98'), self)
        self.tray.setToolTip('AGC 盯屏守护 · 已停止')
        menu = QMenu()
        act_show = menu.addAction('显示主界面')
        act_show.triggered.connect(self._show_normal)
        menu.addAction(self.act_tray_start)
        menu.addAction(self.act_tray_stop)
        menu.addSeparator()
        act_quit = menu.addAction('退出')
        act_quit.triggered.connect(self._quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda r: self._show_normal()
                                    if r == QSystemTrayIcon.DoubleClick else None)
        self.tray.show()

    # ==================================================================
    # 任务列表
    # ==================================================================
    def refresh_tasks(self):
        self._update_task_title()
        for row in self.rows.values():
            row.setParent(None)
            row.deleteLater()
        self.rows = {}

        for task in active_tasks(self.cfg):
            row = TaskRow(task)
            row.selected.connect(self.select_task)
            row.renamed.connect(self._on_renamed)
            row.checkToggled.connect(self._on_check_toggled)
            row.toggled.connect(self._on_toggled)
            row.configure.connect(self.configure_task)
            row.removed.connect(self._on_removed)
            self.task_lay.insertWidget(self.task_lay.count() - 1, row)
            self.rows[task['id']] = row

        self.preview.set_rois([{
            'name': t['id'],
            'label': t.get('name') or t['id'],
            'rect': t['rect'],
            'kinds': checks_on(t),
            'enabled': t.get('enabled', True),
        } for t in active_tasks(self.cfg)])
        self.preview.set_selected(self.selected)
        for tid, row in self.rows.items():
            row.set_selected(tid == self.selected)
        self.wall.set_tasks(active_tasks(self.cfg))
        self.wall.set_verdicts(self._verdicts)
        self.wall.set_selected(self.selected)
        self.tiles.set_tasks(active_tasks(self.cfg))
        self.tiles.set_verdicts(self._verdicts)
        self.tiles.set_selected(self.selected)
        self._fit_task_area()
        self._reset_judge_rows()
        if not self.rows:
            self._sync_detail()
        self._refresh_badge()
        if getattr(self, '_ready', False) and getattr(self, 'panel', None) is not None:
            # 区域列表里显示的是任务名，改名后要跟着变
            self._refresh_capture_panel()

    def _update_task_title(self):
        """标题带上当前是哪套任务——两套任务各存各的，得让人一眼看出在看哪套。"""
        box = getattr(self, 'task_box', None)
        if box is None:
            return
        kind = SidePanel.context_kind(self.cfg)
        label = {'video': 'USB/视频', 'desk_full': '桌面 · 整屏',
                 'desk_regions': '桌面 · 多块区域',
                 'desk_window': '桌面 · 指定窗口'}.get(kind, '')
        box.setTitle('监控任务 · %s' % label if label else '监控任务')
        n = len(active_tasks(self.cfg))
        box.setToolTip('当前这套共 %d 个任务（%s）。两套任务分开存，切换模式不会互相覆盖'
                       % (n, label or '未确定'))

    def _fit_task_area(self):
        """按行数定任务列表高度：1~3 行不出现滚动条，超过 3 行内部滚动。

        固定高度而不是让它参与布局抢夺——否则窗口一高，任务列表就跟着长高，
        空出来的地方全变成没用的留白，预览反而没变大。
        """
        self.empty_tasks.setVisible(not self.rows)
        self.task_area.setVisible(bool(self.rows))
        if self.rows:
            row = next(iter(self.rows.values()))
            row.ensurePolished()
            height = max(row.minimumHeight(), row.sizeHint().height())
            self.task_area.setFixedHeight(min(3, len(self.rows)) * height)

    def _sync_row(self, tid):
        """把配置回填到某一行，并同步预览上的区域标签（不重建控件）。"""
        row = self.rows.get(tid)
        t = self._task(tid)
        if row is None or not t:
            return
        row.sync_from_task(t)
        self.preview.set_rois([{
            'name': x['id'],
            'label': x.get('name') or x['id'],
            'rect': x['rect'],
            'kinds': checks_on(x),
            'enabled': x.get('enabled', True),
        } for x in active_tasks(self.cfg)])
        self.preview.set_selected(self.selected)
        self.wall.set_tasks(active_tasks(self.cfg))
        self.tiles.set_tasks(active_tasks(self.cfg))
        self._refresh_badge()

    def select_task(self, tid):
        if tid not in self.rows:
            return
        self.selected = tid
        self.preview.set_selected(tid)
        self.wall.set_selected(tid)
        self.tiles.set_selected(tid)
        for t, row in self.rows.items():
            row.set_selected(t == tid)
        self._sync_detail()

    def _task(self, tid):
        return task_by_id(self.cfg, tid)

    def _set_all_enabled(self, on):
        # "全部启用/停用"只作用于当前这套：另一套任务在别的模式里，
        # 在这边按一下就把它们统统一开一关，属于越权
        for t in active_tasks(self.cfg):
            t['enabled'] = on
        for tid, row in self.rows.items():
            row.set_enabled(on)
        self._save_cfg()
        self._push_config()
        self._refresh_badge()

    def _on_renamed(self, tid, name):
        t = self._task(tid)
        if not t:
            return
        t['name'] = name
        for r in self.preview._rois:
            if r['name'] == tid:
                r['label'] = name
        self.preview.update()
        self.wall.set_tasks(active_tasks(self.cfg))
        self._save_cfg()
        self._push_config()
        self._sync_detail()

    def _on_check_toggled(self, tid, kind, on):
        """任务行上直接勾选/取消某个判据，不用进弹窗。"""
        t = self._task(tid)
        if not t:
            return
        t.setdefault('checks', default_checks())
        t['checks'].setdefault(kind, dict(default_checks()[kind]))['on'] = bool(on)

        need_cfg = False
        if on:
            c = t['checks'][kind]
            # 文字判据没有关键字/模板时勾上也判不了，直接拉弹窗让用户填
            if kind == KIND_TEXT and not (c.get('template') or c.get('keyword', '').strip()):
                need_cfg = True
            if not t.get('enabled', True):
                t['enabled'] = True
                self.rows[tid].set_enabled(True)
        if not checks_on(t):
            # 一个都不勾 = 这块区域没判据，自动停用但保留配置
            t['enabled'] = False
            self.rows[tid].set_enabled(False)
            self._toast('「%s」已取消全部监测项，区域自动停用（配置保留）' % t.get('name'))
        else:
            self._toast('「%s」已%s%s' % (t.get('name'),
                                        '勾选' if on else '取消',
                                        KIND_LABELS.get(kind, kind)))

        # 只同步这一行，不重建整个列表——重建会把正在展开的多选下拉框一起销毁，
        # 用户就没法接着勾下一项了
        self._sync_row(tid)
        self.select_task(tid)
        self._save_cfg()
        self._push_config()
        if need_cfg:
            self._open_task_dialog(tid, is_new=False)
    def _on_toggled(self, tid, on):
        t = self._task(tid)
        if t:
            t['enabled'] = on
            self._save_cfg()
            self._push_config()
            self._refresh_badge()

    def _on_removed(self, tid):
        if self._is_locked():
            self._toast('区域已锁定：解锁后才能删除任务')
            return
        t = self._task(tid)
        if not t:
            return
        # 区域任务：任务框 = 那块区域，删任务必须连区域一起删。
        # 以前只删任务不删区域，出现两个后遗症：
        #   1. 屏幕上那道虚线框还在（框是按区域摆的），看着像没删掉；
        #   2. 下一次 _sync_region_tasks（拖框、刷新面板、切模式都会触发）
        #      又按区域把任务重新生成出来，任务"复活"。
        rid = t.get('region') or None
        tip = ('\n\n这块区域是从屏幕上框出来的，区域本身也会一起删掉'
               '（屏幕上那道虚线框随之消失）。' if rid else '')
        if QMessageBox.question(self, '删除任务',
                                '确定删除任务「%s」？该区域将不再监测。%s'
                                % (t.get('name'), tip)) != QMessageBox.Yes:
            self.rows[tid].set_enabled(t.get('enabled', True))
            return
        if rid:
            sc = self.cfg.setdefault('source', {}).setdefault('screen', {})
            sc['regions'] = [r for r in (sc.get('regions') or [])
                             if str(r.get('id')) != str(rid)]
            if not sc['regions'] and sc.get('mode') == 'regions':
                # 一块不剩：退回整屏，否则 regions 模式会去抓一张空图
                sc['mode'] = 'full'
        self.cfg['tasks'] = [x for x in self.cfg['tasks'] if x['id'] != tid]
        self.history.pop(tid, None)
        if self.selected == tid:
            mine = active_tasks(self.cfg)
            self.selected = mine[0]['id'] if mine else None
        self.refresh_tasks()
        if rid:
            # 重新摆桌面虚线框 + 刷新侧栏区域列表；只剩 0 块时视图会退回整幅
            self._refresh_capture_panel()
            self._set_view(self._view_for_context())
        self._save_cfg()
        self._push_config()
        if self.selected:
            self.select_task(self.selected)

    def configure_task(self, tid):
        self._open_task_dialog(tid, is_new=False)

    def _open_task_dialog(self, tid, is_new=False):
        t = self._task(tid)
        if not t:
            return
        dlg = TaskDialog(t, self.cfg, frame_provider=self._frame_bgr, parent=self)
        if dlg.exec() == QDialog.Accepted:
            new_task = dlg.result_task()
            self.cfg['tasks'] = [new_task if x['id'] == tid else x
                                 for x in self.cfg['tasks']]
            self.refresh_tasks()
            self.select_task(tid)
            self._save_cfg()
            self._push_config()
            self._toast('区域「%s」已保存（%s）'
                        % (new_task.get('name'),
                           ' + '.join(KIND_LABELS.get(k, k)
                                      for k in checks_on(new_task)) or '未勾选监测项'))
        elif is_new:
            # 取消 = 不要这块区域，直接回滚，避免留下一堆未配置的空任务
            self.cfg['tasks'] = [x for x in self.cfg['tasks'] if x['id'] != tid]
            mine = active_tasks(self.cfg)
            self.selected = mine[0]['id'] if mine else None
            self.refresh_tasks()
            self._save_cfg()
            self._push_config()

    def _locate_selected(self):
        if self.selected:
            self.preview.set_selected(self.selected)
            self.preview.setFocus()

    # ------------------------------------------------------------------
    # 未开始监测时的"先看画面"
    # ------------------------------------------------------------------
    def _auto_preview(self, force=False):
        """视频类三种采集方式：没在跑也先抓一帧显示出来。

        返回是否真的发起了一次取帧。为什么必须有这一步见 prefetch.py 开头：
        框选任务发生在"还没开始"的时候，没有画面就拖不出框，现场看到的就是
        "点框选新任务一直打不开"。
        """
        if self._exiting or self._stopping or self.source is not None:
            return False
        if self.worker is not None and self.worker.isRunning():
            return False
        if not can_prefetch(self.cfg):
            return False
        if self._last_qimage is not None and not force:
            return False
        if self._prefetch.busy:
            return False
        if not self._prefetch.grab(self.cfg):
            return False
        self.preview.set_idle_text('正在取画面…')
        return True

    def _on_prefetch(self, generation, frame, err):
        if generation != self._prefetch.generation:
            return
        if frame is not None:
            self.on_frame(to_qimage(frame))
            if self._arm_after_prefetch:
                self._arm_after_prefetch = False
                self.preview.setFocus()
                self.preview.set_armed(True)
                self._toast('画面已就绪：在画面上拖出要监测的区域（Esc 取消）')
            else:
                self._toast('画面已就绪，可以「框选新任务」了')
            return
        self._arm_after_prefetch = False
        if err:
            self._toast(err)
        if self._last_qimage is None:
            self._apply_idle_hint()

    def _hint_add(self):
        """点击后进入"框选待命"：光标变十字，框完一块自动退出。

        没有画面时不让进待命——十字光标画不出框，用户会以为软件卡住了。
        但"没有画面"在 USB / 视频文件 / 网络流三种模式下现在会自动去取一帧
        （取到就自动进待命），不再要求用户先点"开始监测"绕一圈。
        """
        if self._is_locked():
            self._toast('区域已锁定：先点工具栏「锁定」解锁，才能框选新任务')
            return
        if self.preview.armed():
            self.preview.set_armed(False)
            return
        if self._last_qimage is None:
            if self._context() == 'desk_full':
                self._pick_regions(single_task=True)
                return
            if self._context() == 'desk_regions':
                self._pick_regions()
                return
            if self.worker is not None and self.worker.isRunning():
                self._toast('还没有收到新画面，请检查采集来源')
                return
            if self._context() == 'desk_window':
                started = self._prefetch.grab(self.cfg)
            else:
                started = self._auto_preview()
            if started or self._prefetch.waiting:
                self._arm_after_prefetch = True
                self._toast('正在从采集源取画面，取到就可以直接拖框…')
            else:
                self._toast('暂时没有画面，请检查来源后再点「框选新任务」')
            return
        self.preview.set_armed(True)
        self.preview.setFocus()
        self._toast('鼠标已变十字，在画面上拖出要监测的区域（Esc 取消）')

    def _on_armed_changed(self, on):
        if on:
            self.btn_add.setText('框选中…（Esc 取消）')
            self.btn_add.setObjectName('primary')
        else:
            self.btn_add.setText('框选新任务')
            self.btn_add.setObjectName('addTask')
        self.btn_add.style().unpolish(self.btn_add)
        self.btn_add.style().polish(self.btn_add)

    # ==================================================================
    # 预览交互
    # ==================================================================
    def _on_roi_created(self, rect):
        if self._is_locked():
            self._toast('区域已锁定：解锁后才能框选新任务')
            return
        if self._context() == 'desk_regions':
            # 多块区域模式下"一块区域就是一个任务"，要加任务就去屏幕上加一块区域，
            # 不能在画面上再框一层（那样两块画面会重叠，判据也说不清在判谁）
            self._toast('多块区域模式下，框区域就是加任务：点右侧「添加区域…」')
            return
        tid = next_task_id(self.cfg)
        # 记录建任务时的采集方式：这条任务从此只属于这一套，
        # 切到另一套模式时不会再冒出来（坐标系不一样，留着也是错的）
        task = make_task(tid, '区域 %d' % (len(active_tasks(self.cfg)) + 1), rect,
                         cooldown=int((self.cfg.get('notify') or {}).get('cooldown', 300)),
                         scope=current_scope(self.cfg))
        # 新区域先默认勾"卡死"（最常见的诉求），弹窗里再按需加减。
        # D 用 FREEZE_MIN_D 而不是"全局默认值"：V8 起判定时长在任务上，
        # 全局那份已经删了；121 秒是现场口径的硬下限。
        task['checks'][KIND_FREEZE].update({'on': True, 'D': FREEZE_MIN_D})
        self.cfg['tasks'].append(task)
        self.refresh_tasks()
        self.select_task(tid)
        self._save_cfg()
        self._push_config()
        # 框好之后立刻问"这块要监测什么"：三个勾选项 + 命名
        self._open_task_dialog(tid, is_new=True)

    def _on_roi_changed(self, tid, rect):
        if self._is_locked():
            self._toast('区域已锁定：解锁后才能改动任务框')
            return
        t = self._task(tid)
        if not t:
            return
        if t.get('region'):
            # 区域任务的框等于那块区域，改框就等于改采集范围——那样两处配置
            # 会各说一套。要挪就回到屏幕上重框（区域行里的 × 删掉再添加）
            self._toast('这块的框跟它框的区域绑在一起，要改请重框区域')
            return
        t['rect'] = rect
        for r in self.preview._rois:
            if r['name'] == tid:
                r['rect'] = rect
        self._save_cfg()
        self._push_config()

    def _on_roi_deleted(self, tid):
        if tid:
            self._on_removed(tid)

    # ==================================================================
    # 桌面采集区域（多块）
    # ==================================================================
    def _pick_regions(self, single_task=False):
        """在屏幕上连续框多块区域，**每块直接成为一个监测任务**。

        为什么在屏幕上框而不在软件画面上框：这一层框的就是"要监视哪几块屏幕"，
        框完即任务，任务框等于这个区域本身。所以软件里不需要、也不应该再框一次
        （画面上那张"整幅 + 区域框"的视图在多块区域模式下根本不会出现）。
        """
        if self._is_locked():
            self._toast('区域已锁定：先解锁再添加区域（防止误碰改坏已有区域）')
            return
        from .screen_pick import pick_regions, pick_screen_task
        sc = self.cfg.setdefault('source', {}).setdefault('screen', {})
        idx = int(sc.get('index', 0) or 0)
        if self._screen_geo() is None:
            self._toast('找不到目标显示器，请在采集设置里重新选择')
            return
        generation = self._prefetch.generation
        was_visible = self.isVisible()
        # 先把已有的虚线框藏起来：框选遮罩的底图是全屏截图，
        # 留着框会被截进去，新框的位置就凭感觉对了
        self.frames.set_visible(False)
        self.hide()
        QApplication.processEvents()
        time.sleep(0.18)                  # 等窗口真的消失，否则会把自己抓进去
        QApplication.processEvents()
        try:
            if single_task:
                rect, img = pick_screen_task(idx, self)
            else:
                rects = pick_regions(idx, self)
        finally:
            self.frames.set_visible(True)
            if was_visible:
                self.show()
                self.raise_()
                self.activateWindow()
        if generation != self._prefetch.generation or self._is_locked():
            return
        if single_task:
            if img is None:
                self._toast('没有取得桌面画面，请检查显示器和抓屏权限')
            elif rect:
                self.on_frame(img)
                self._on_roi_created(rect)
            return
        if not rects:
            return
        old_screen = dict(sc)
        if sc.get('mode') == 'window' and self.stop() is False:
            return
        for rect in rects:
            sc.setdefault('regions', []).append(
                {'id': next_region_id(self.cfg), 'rect': list(rect)})
        sc['mode'] = 'regions'
        stale = _disable_moved_tasks(self.cfg, old_screen)
        self._sync_region_tasks()
        if stale:
            self._banner('已停用 %d 个窗口任务，请按整屏位置重新框选。' % stale, warn=True)
        self._refresh_capture_panel()
        self._set_view('tiles')
        self._toast('已加入 %d 块区域，各成一个任务；判据在任务行里按需调整'
                    % len(rects))
        self._restart_if_running()

    def _remove_region(self, rid):
        if self._is_locked():
            self._toast('区域已锁定：解锁后才能删除区域')
            return
        sc = self.cfg.setdefault('source', {}).setdefault('screen', {})
        regs = [r for r in (sc.get('regions') or []) if r.get('id') != rid]
        if len(regs) == len(sc.get('regions') or []):
            return
        sc['regions'] = regs
        if not regs and sc.get('mode') == 'regions':
            sc['mode'] = 'full'
        self._sync_region_tasks()
        self.refresh_tasks()
        self._refresh_capture_panel()
        self._set_view(self._view_for_context())
        self._restart_if_running()

    def _rebuild_region_tasks(self):
        """丢掉现有区域任务，按当前区域重建（判据参数回到默认）。"""
        n = len(region_tasks(self.cfg))
        if n and QMessageBox.question(
                self, '按区域重建任务',
                '会删除现有 %d 个区域任务（含各自的判据设置）并按区域重新生成，继续？'
                % n) != QMessageBox.Yes:
            return
        self.cfg['tasks'] = [t for t in self.cfg['tasks'] if not t.get('region')]
        self._sync_region_tasks()
        self._refresh_capture_panel()
        self._toast('已按 %d 块区域重建任务' % len(screen_regions(self.cfg)))

    def _sync_region_tasks(self):
        """让任务跟着区域走：每块区域一个任务，**任务框就是这块区域的整屏坐标**。

        区域与任务的对应关系用 region id 记，不用下标——删掉中间一块时，
        下标会整体前移，整排任务都会"串位"；id 不会。

        坐标直接用区域自己的 rect，不再换算成"画布位置"：采集帧是整屏原帧，
        区域在哪，任务就框在哪，判定与分屏显示吃的是同一批像素。
        """
        regs = screen_regions(self.cfg)
        exist = dict((t.get('region'), t) for t in self.cfg['tasks']
                     if t.get('region'))
        d_def = FREEZE_MIN_D
        cooldown = int((self.cfg.get('notify') or {}).get('cooldown', 300))
        for i, r in enumerate(regs):
            t = exist.get(r['id'])
            if t is None:
                t = make_task(next_task_id(self.cfg), '区域 %d' % (i + 1),
                              r['rect'], cooldown=cooldown, scope=SCOPE_DESK)
                t['region'] = r['id']
                t['checks'][KIND_FREEZE].update({'on': True, 'D': d_def})
                self.cfg['tasks'].append(t)
            else:
                t['rect'] = list(r['rect'])
        ids = set(r['id'] for r in regs)
        self.cfg['tasks'] = [t for t in self.cfg['tasks']
                             if not t.get('region') or t['region'] in ids]
        self.refresh_tasks()
        self._save_cfg()
        self._push_config()

    def _refresh_capture_panel(self):
        """把当前采集配置与区域列表刷到右侧面板。"""
        if getattr(self, 'panel', None) is None:
            return
        self.panel.load(self.cfg)
        names = dict((t.get('region'), t.get('name'))
                     for t in self.cfg['tasks'] if t.get('region'))
        regs = [{'id': r['id'], 'rect': r['rect'], 'name': names.get(r['id'])}
                for r in screen_regions(self.cfg)]
        self.panel.set_regions(regs)
        self.panel.set_view(self._view_for_context(
            'zoom' if self._is_zoom() else 'tiles' if self._is_tiles()
            else 'overview'))
        self._apply_idle_hint()
        self._sync_mode_buttons()
        self._sync_screen_frames()

    def _apply_idle_hint(self):
        """画面空着时，按当前来源给一句"接下来该做什么"。

        外部推流是唯一一种"本机拿不到画面"的来源：选了它，画面区会一直空着，
        不给说明的话现场只会觉得"这个模式是坏的"。
        """
        if self._last_qimage is not None:
            return
        kind = (self.cfg.get('source') or {}).get('type') or 'usb'
        if kind == 'external':
            self.preview.set_idle_text('外部推流 · 等其它程序推画面（本机不取流）')
        elif kind == 'screen' and self._context() != 'desk_regions':
            self.preview.set_idle_text('还没有画面 · 点「框选新任务」选择监测区域')
        else:
            self.preview.set_idle_text('还没有画面 · 检查采集设置，或点「开始监测」')

    def _sync_mode_buttons(self):
        """工具栏里那些"只在某种采集方式下才有意义"的按钮，跟着模式显隐。"""
        regions = (SidePanel.context_kind(self.cfg) == 'desk_regions')
        on = bool((self.cfg.get('window') or {}).get('screen_frames', True))
        if getattr(self, 'btn_frames', None) is not None:
            # 先同步状态再显隐：setChecked 会触发 toggled，导致"打开界面就写一次配置"
            self.btn_frames.blockSignals(True)
            self.btn_frames.setChecked(on)
            self.btn_frames.blockSignals(False)
            self.btn_frames.setText('隐藏边框' if on else '显示边框')
        if getattr(self, 'act_frames', None) is not None:
            self.act_frames.setVisible(regions)

    # ------------------------------------------------------------------
    # 桌面上的可移动虚线框
    # ------------------------------------------------------------------
    def _screen_geo(self):
        """目标显示器在屏幕坐标系里的矩形（逻辑像素，比例与抓屏一致）。"""
        sc = (self.cfg.get('source') or {}).get('screen') or {}
        screens = QApplication.screens()
        idx = int(sc.get('index', 0) or 0)
        if not 0 <= idx < len(screens):
            return None
        return screens[idx].geometry()

    def _sync_screen_frames(self):
        """按配置把虚线框摆到屏幕上：只有"桌面多块区域 + 开着边框开关"才显示。"""
        if getattr(self, 'frames', None) is None:
            return
        want = bool((self.cfg.get('window') or {}).get('screen_frames', True))
        if not want or SidePanel.context_kind(self.cfg) != 'desk_regions':
            self.frames.clear()
            return
        self.frames.set_visible(True)
        self.frames.set_regions(self._screen_geo(), screen_regions(self.cfg))

    def _on_frames_toggled(self, on):
        on = bool(on)
        self.cfg.setdefault('window', {})['screen_frames'] = on
        self.btn_frames.setText('隐藏边框' if on else '显示边框')
        self.btn_frames.setToolTip(
            '点一下把桌面上的虚线边框收起来（区域照常监测）' if on else
            '点一下在桌面上显示区域边框，拖它可以直接挪区域')
        if getattr(self, 'panel', None) is not None:
            self.panel.set_frames(on)        # 和侧栏那个勾选框保持同步
        self._persist_window()
        self._sync_screen_frames()
        self._toast('桌面上显示区域边框' if on else '已隐藏桌面边框（区域照常监测）')

    def _apply_lock(self, on, persist=True, quiet=False):
        """锁定/解锁：一处开关管住"所有能改区域几何形状"的入口。

        为什么做全局而不是每个框一个锁：现场只有一个人值班，锁是"我现在不要
        改它"的意思，不是权限。一个按钮比 N 个锁好找，也不会出现"这块锁了
        那块没锁"的混乱。
        """
        on = bool(on)
        if getattr(self, 'preview', None) is not None:
            self.preview.set_locked(on)
        if getattr(self, 'frames', None) is not None:
            self.frames.set_locked(on)       # 桌面虚线框
        if getattr(self, 'panel', None) is not None:
            self.panel.set_locked(on)         # 侧栏里的框选/添加/重建/删除
        if getattr(self, 'btn_lock', None) is not None:
            self.btn_lock.blockSignals(True)
            self.btn_lock.setChecked(on)
            self.btn_lock.blockSignals(False)
            self.btn_lock.setText('已锁定' if on else '锁定')
            self.btn_lock.setToolTip(
                '区域已锁定：点一下解锁后才能框选、拖动、缩放或删除'
                if on else
                '锁定所有区域的位置与大小：锁定后不能框选、拖动、缩放、删除')
        self.cfg.setdefault('window', {})['locked'] = on
        if persist:
            self._persist_window()
        if not quiet:
            self._toast('区域已锁定：位置和大小改不了了' if on
                        else '已解锁：可以框选、拖动、改大小了')

    def _is_locked(self):
        try:
            return bool(self.preview.locked())
        except Exception:
            return False

    def _on_region_dragged(self, rid, rect):
        """屏幕上的框被拖过：区域坐标改成新的，任务框跟着走。"""
        if self._is_locked():
            self._toast('区域已锁定：解锁后才能拖动区域')
            return
        sc = (self.cfg.get('source') or {}).get('screen') or {}
        hit = False
        for r in (sc.get('regions') or []):
            if str(r.get('id')) == rid:
                r['rect'] = list(rect)
                hit = True
                break
        if not hit:
            return
        # 采集帧是整屏原帧，区域只决定"框在哪"（任务的 rect），
        # 不用重启采集源：所以拖完立刻生效，也不重置判据状态。
        self._sync_region_tasks()
        self._refresh_capture_panel()
        self._toast('区域位置已更新，任务框已跟着移动')

    def _on_frame_picked(self, rid):
        t = next((x for x in self.cfg['tasks'] if x.get('region') == rid), None)
        if t is None:
            return
        self.select_task(t['id'])
        self.configure_task(t['id'])

    def _switch_scope(self, tip=''):
        """采集方式换族（USB/视频 ↔ 桌面）时，把界面整套换成对应那套任务。

        两套任务各存各的（`task['scope']`），互不覆盖：
        切过去看到的是那套自己的任务、自己的判定结果，切换回来原样还在。
        """
        self.selected = None
        self._verdicts = {}
        self._judge_rows = {}
        self.refresh_tasks()
        mine = active_tasks(self.cfg)
        if mine:
            self.select_task(mine[0]['id'])
        self._refresh_capture_panel()
        self._set_view(self._view_for_context())
        name = SCOPE_TEXT.get(current_scope(self.cfg), '')
        if tip:
            self._toast(tip)
        else:
            self._toast('已切到%s任务（两套任务分开管理，各不覆盖）' % name)

    def _on_capture_changed(self):
        """侧栏和设置对话框走同一个切源入口。"""
        if not getattr(self, '_ready', False):
            return
        cfg = copy.deepcopy(self.cfg)
        sc = cfg['source']['screen']
        sc.update(self.panel.capture())
        if sc == self.cfg['source']['screen']:
            return
        if sc['mode'] == 'regions' and not sc.get('regions'):
            # 未框选前仍使用原坐标系，取消也不能留下半切换状态。
            self._pick_regions()
            self._refresh_capture_panel()
            return
        running = self.worker is not None and self.worker.isRunning()
        same_target = _screen_target(sc) == _screen_target(self.cfg['source']['screen'])
        if self._apply_settings(cfg) and running and same_target:
            self.start()

    def _restart_if_running(self):
        """采集范围一变，正在跑的这一路必须重开：源对象是按旧范围建的。"""
        if self.worker is None or not self.worker.isRunning():
            return
        if (self.cfg.get('source') or {}).get('type') != 'screen':
            return
        if self.stop() is False:
            return
        if any(t.get('enabled', True) for t in active_tasks(self.cfg)):
            self.start()

    def _pick_replay_video(self):
        """回放模式：换一个视频文件（侧栏「选择视频…」）。

        只改"回放路径"这一项：不动任务、不动采集参数。换完立刻按新片子重开，
        不用为了换个文件去开一遍设置弹窗。

        这个按钮早前只是个摆设（没接任何槽，点了完全没反应），而且对 USB /
        网络流 / 外部推流三种来源同样显示——那三种的画面根本不来自本机文件，
        摆在那里只会让人以为"要先上传一段视频"。现在只有回放模式才出现。
        """
        if (self.cfg.get('source') or {}).get('type') != 'replay':
            return
        old = ((self.cfg.get('source') or {}).get('replay') or {}).get('path') or ''
        path, _ = QFileDialog.getOpenFileName(
            self, '选择回放视频', old or ROOT, '视频文件 (*.mp4 *.avi *.mkv *.mov)')
        if not path:
            return
        if path == old:
            return
        running = self.worker is not None and self.worker.isRunning()
        cfg = copy.deepcopy(self.cfg)
        cfg['source']['replay']['path'] = path
        if not self._apply_settings(cfg):
            return
        if running:
            self.start()
        self._toast('回放视频已更换：%s' % os.path.basename(path))

    # ==================================================================
    # 运行控制
    # ==================================================================
    def start(self):
        if self.worker is not None and self.worker.isRunning():
            return
        if self.source is not None and self.stop() is False:
            return
        mine = active_tasks(self.cfg)
        if not mine:
            kind = SidePanel.context_kind(self.cfg)
            if kind == 'desk_regions':
                QMessageBox.information(
                    self, '还没有监控区域',
                    '当前是桌面"多块区域"模式：请在右侧「采集」里点「添加区域…」，'
                    '在屏幕上框出要监视的几块。\n\n'
                    '（USB/视频那套任务只会在 USB 模式下出现，两套任务分开管理。）')
            else:
                QMessageBox.information(
                    self, '还没有监控任务',
                    '当前这一模式还没有任务。请在右侧「任务」里点「框选新任务」，'
                    '在画面上拖出一块区域。')
            return
        if not any(t.get('enabled', True) for t in mine):
            QMessageBox.information(self, '没有启用的任务',
                                    '当前模式下的任务都已停用。'
                                    '请至少启用一个任务再开始监测。')
            return

        # 预取线程必须退干净再去开设备：Windows 上摄像头是独占的，
        # 两边同时开，后来的一定拿到"设备被占用"。
        self._arm_after_prefetch = False
        self._prefetch.cancel()
        if self._prefetch.wait_idle(2.5) is False:
            self._toast('预取设备尚未释放，请稍后再点「开始监测」')
            return

        src_cfg = self.cfg.get('source') or {}
        replay = None
        self.source = None
        if src_cfg.get('type') == 'replay':
            path = (src_cfg.get('replay') or {}).get('path') or ''
            if not path or not os.path.exists(path):
                path, _ = QFileDialog.getOpenFileName(
                    self, '选择回放视频', ROOT, '视频文件 (*.mp4 *.avi *.mkv *.mov)')
                if not path:
                    return
                cfg = copy.deepcopy(self.cfg)
                cfg['source']['replay']['path'] = path
                if not self._apply_settings(cfg):
                    return
                src_cfg = self.cfg['source']
            replay = {'path': path, 'speed': float((src_cfg.get('replay') or {})
                                                   .get('speed', 6))}
        else:
            try:
                self.source = create_source(self.cfg)
                self.source.start()
            except Exception as exc:
                QMessageBox.warning(self, '无法启动采集', str(exc))
                self.source = None
                return

        # 交给判据线程的任务只要当前这一套（见 _push_config 的说明）
        run_cfg = dict(self.cfg)
        run_cfg['tasks'] = active_tasks(self.cfg)
        self.worker = MonitorWorker(run_cfg, source=self.source, replay=replay,
                                    events_dir=(self.cfg.get('store') or {}).get('dir', 'events'))
        self._connect_worker()

        # 回放模式才显示播放条；实时采集没有总时长，显示出进度条会误导
        self._replay_paused = False
        self._seeking = False
        self._replay_dur = 0.0
        if replay:
            try:
                probe = ReplaySource(replay['path'])
                try:
                    self._replay_dur = probe.duration
                finally:
                    probe.close()
            except Exception:
                self._replay_dur = 0.0
            self.sld_play.blockSignals(True)
            self.sld_play.setValue(0)
            self.sld_play.blockSignals(False)
            self.lbl_playtime.setText('00:00 / %s' % self._fmt_sec(self._replay_dur))
            self.btn_play.setText('暂停')
            # 把配置里的倍速同步到下拉框，避免"配置 2× 界面却显示 1×"
            spd = float(replay.get('speed', 1.0) or 1.0)
            for i in range(self.cmb_speed.count()):
                if abs(float(self.cmb_speed.itemData(i) or 0) - spd) < 1e-6:
                    self.cmb_speed.blockSignals(True)
                    self.cmb_speed.setCurrentIndex(i)
                    self.cmb_speed.blockSignals(False)
                    break
            self.playbar.setVisible(True)
        else:
            self.playbar.setVisible(False)
        self.worker.start()

        # 拖进度条时若回放已结束，会先 start 再定位到这里
        pend = getattr(self, '_pending_seek', None)
        if replay and pend is not None:
            self._pending_seek = None
            worker = self.worker
            QTimer.singleShot(120, lambda: (self.worker is worker and worker.isRunning()
                                            and worker.replay_seek(pend)))


        self._start_ts = time.monotonic()
        self._tick.start()
        self._apply_self_hide()
        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.act_tray_start.setEnabled(False)
        self.act_tray_stop.setEnabled(True)
        self._set_tray_icon('#2E9E5B')
        self.frames.set_running(True)     # 桌面上的框从灰虚线变成蓝虚线
        label = replay['path'] if replay else (self.source.describe() if self.source else '')
        self.status_left.setText('状态：监测中（%s）' % os.path.basename(str(label)))
        # 首帧还没到的那一两秒，画面区挂的是"正在接收画面"，不是"已停止"
        self.preview.set_idle_text('正在接收画面…')
        self._refresh_badge()

    def _apply_self_hide(self):
        """桌面采集期间把本程序隐身，避免自己的窗口挡住/混进被监视画面。

        只在跑着的时候隐身：平时用系统截图工具截本软件还得能截到。
        """
        src = self.cfg.get('source') or {}
        sc = src.get('screen') or {}
        want = (src.get('type') == 'screen'
                and bool(sc.get('hide_self', True))
                and self.worker is not None and self.worker.isRunning())
        if not want:
            self.hider.stop()
            return
        if hide_supported() and self.hider.start():
            self._hide_warned = False
            return

        # 隐身没生效：说清楚后果，并给出"压住了哪几块"这种能落地的话，
        # 别只丢一句"不支持"。每轮启动只提示一次（自动重启会反复走这里）。
        self.hider.stop()
        n = self._covered_regions()
        if n and not self._hide_warned:
            self._hide_warned = True
            self._banner('本机不能让本软件对抓屏隐身（需 Win10 2004 及以上）：'
                         '这个窗口正压着 %d 块监视区域，画面里会出现本软件自己。'
                         '请把窗口挪开，或改用「指定窗口」采集。' % n, warn=True)
        elif not self._hide_warned:
            self._hide_warned = True
            self._banner('抓屏隐身没设上（可能被系统策略限制）：'
                         '本软件窗口压在监视区域上时仍会挡住画面。', warn=True)

    def _covered_regions(self):
        """本窗口正压住几块监视区域（只在这种"一块区域一个任务"的模式下有意义）。"""
        try:
            if SidePanel.context_kind(self.cfg) != 'desk_regions':
                return 0
            geo = self._screen_geo()
            if geo is None or geo.width() <= 0 or geo.height() <= 0:
                return 0
            me = self.frameGeometry()
            n = 0
            for r in screen_regions(self.cfg):
                rect = r.get('rect') or []
                if len(rect) != 4:
                    continue
                box = QRect(int(geo.x() + rect[0] * geo.width()),
                            int(geo.y() + rect[1] * geo.height()),
                            max(1, int(rect[2] * geo.width())),
                            max(1, int(rect[3] * geo.height())))
                inter = box.intersected(me)
                # 压住四分之一以上才算"挡着了"：擦边不算，否则一开就报
                if inter.width() * inter.height() >= box.width() * box.height() * 0.25:
                    n += 1
            return n
        except Exception:
            return 0

    def _connect_worker(self):
        # stop/wait 不能撤回已排入 Qt 主线程的回调。只接收当前实例的信号。
        worker = weakref.ref(self.worker)

        def connect(signal, slot):
            def deliver(*args):
                if self.worker is not None and worker() is self.worker:
                    slot(*args)
            signal.connect(deliver, Qt.QueuedConnection)

        def display_preview():
            data = self.worker.take_preview()
            if 'frame' in data:
                self.on_frame(data['frame'])
            if 'health' in data:
                self.on_health(data['health'])
            if 'replay' in data:
                self._on_replay_state(data['replay'])

        connect(self.worker.preview_ready, display_preview)
        connect(self.worker.tasks_ready, self.on_tasks)
        # wait 期间主线程不能接收排队的信号。直连只留存本轮事件，仍由主线程消费。
        events = self._worker_events = deque()
        self.worker.event_ready.connect(events.append, Qt.DirectConnection)
        connect(self.worker.event_ready, lambda _ev: self.on_event(events.popleft()))
        connect(self.worker.failed, self._on_failed)
        connect(self.worker.finished, self._on_worker_finished)

    def _drain_worker_events(self):
        while self._worker_events:
            self.on_event(self._worker_events.popleft())

    def _stop_pending(self, reason):
        self._tick.stop()
        self.status_left.setText('状态：停止中')
        self.badge.setText('停止中')
        self.btn_start.setEnabled(False)
        self.act_tray_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self.act_tray_stop.setEnabled(True)
        self._toast(reason)

    def stop(self, *, replay_ended=False):
        self._stopping = True
        self._prefetch.cancel()
        self._arm_after_prefetch = False
        self._pending_seek = None
        self._replay_ended = False
        if self.worker is not None:
            self.worker.stop()
            if not self.worker.wait(6000):
                self._stop_pending('判据线程尚未退出，请稍后再点「停止」')
                return False
            self.worker = None
            self._drain_worker_events()
        if self.source is not None:
            try:
                stopped = self.source.stop()
            except Exception:
                self._stop_pending('停止采集失败，请检查设备后重试')
                return False
            if stopped is False:
                self._stop_pending('采集设备尚未释放，请稍后再点「停止」')
                return False
            self.source = None
        if self._prefetch.wait_idle(2.5) is False:
            self._stop_pending('预取设备尚未释放，请稍后再点「停止」')
            return False
        self._stopping = False
        self._source_offline = False
        self._tick.stop()
        self._start_ts = None
        # 退出隐身：不然用系统截图工具截本软件，会截出一块"洞"
        self.hider.stop()
        self.frames.set_running(False)
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self.act_tray_start.setEnabled(True)
        self.act_tray_stop.setEnabled(False)
        self._set_tray_icon('#8A8F98')
        self._refresh_badge()
        if replay_ended:
            # 自然结束保留画面与播放条，即使结束时主窗隐藏在托盘。
            self.btn_play.setText('播放')
            self._replay_paused = self._replay_ended = True
            self.status_left.setText('状态：回放已停止')
            return
        self._clear_sample('已停止 · 点「开始监测」继续')
        self.status_right.clear()
        # 停了就把播放条收起来：再按播放也没有回放线程可控制了
        if hasattr(self, 'playbar'):
            self.playbar.setVisible(False)
            self.btn_play.setText('暂停')
            self._replay_paused = False
            self._replay_dur = 0.0
        self.status_left.setText('状态：已停止')

    def _clear_sample(self, hint):
        self._last_qimage = None
        self._verdicts = {}
        self.history.clear()
        self.preview.set_idle_text(hint)
        self.preview.set_frame(None)
        self.tiles.clear()
        self.wall.clear()
        for row in self.rows.values():
            row.update_verdict(None)
        self._reset_judge_rows()
        self._sync_detail()

    def _on_worker_finished(self):
        if self.worker is None:
            return
        live, stopping = self.source is not None, self._stopping
        if self.stop(replay_ended=not live and not stopping) is False:
            return
        if live and not stopping:
            self.status_left.setText('状态：监测异常停止')

    def _on_failed(self, msg):
        self.status_right.setText(msg)
        if '摄像头' in msg or '来源' in msg or '采集' in msg:
            self._record({'time': time.strftime('%H:%M:%S'), 'level': '警告',
                          'task': '采集', 'text': msg, 'shot': ''})

    def _refresh_badge(self):
        running = self.worker is not None and self.worker.isRunning()
        # 只统计当前这一套任务：另一套的"已启用 3/5"放在这个模式里没有意义，
        # 而且会让人以为总共有 8 个任务在跑
        mine = active_tasks(self.cfg)
        on = sum(1 for t in mine if t.get('enabled', True))
        total = len(mine)
        if running and self._source_offline:
            self.badge.setText('采集异常 ｜ 已暂停判定')
            self.badge.setStyleSheet('background:#FFF0DD;color:#884700;')
        elif running and self._start_ts is not None:
            up = int(time.monotonic() - self._start_ts)
            clock = '%02d:%02d:%02d' % (up // 3600, (up % 3600) // 60, up % 60)
            self.badge.setText('● 运行中 ｜ 已启用 %d/%d ｜ %s' % (on, total, clock))
            self.badge.setStyleSheet('background:#E4F6EE;color:#126946;')
        else:
            self.badge.setText('● 未运行 ｜ 已启用 %d/%d' % (on, total))
            self.badge.setStyleSheet('background:#EDF2F6;color:#455C70;')

    # ==================================================================
    # 工作线程回调
    # ==================================================================
    def on_frame(self, img):
        self._last_qimage = img
        # 舞台比例默认 16:9；源画面比例差得远（比如 4:3 的老录像、手机竖屏）
        # 就跟随源比例，否则会在 16:9 盒子里留两条很宽的黑边，画面反而变小。
        h = img.height() if img is not None else 0
        if h:
            r = img.width() / float(h)
            self.stage.set_ratio(16.0 / 9.0 if abs(r - 16.0 / 9.0) <= 0.08 else r)
        if self._is_tiles():
            # 分屏视图自己按区域裁块——帧是整屏原帧，它只取框选的那几块
            self.tiles.set_frame(img)
            return
        self.preview.set_frame(img)
        if self._is_zoom():
            self.wall.set_frame(img)

    def _frame_bgr(self):
        img = self._last_qimage
        if img is None:
            return None
        img = img.convertToFormat(QImage.Format_RGB888)
        w, h = img.width(), img.height()
        stride = img.bytesPerLine()
        arr = np.frombuffer(img.bits(), dtype=np.uint8)
        if arr.size < stride * h:
            return None
        arr = arr.reshape(h, stride)[:, :w * 3].reshape(h, w, 3)
        return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR).copy()

    def on_tasks(self, payload):
        """一次判定结果 = 一个"判定时间点"，画面下方的播报条按它刷新。"""
        tasks = payload.get('tasks') or {}
        for tid, v in tasks.items():
            row = self.rows.get(tid)
            if row is not None:
                row.update_verdict(v)
            self._verdicts[tid] = v
            self.history[tid] = list((payload.get('history') or {}).get(tid, []))[-180:]
        if self._is_zoom():
            self.wall.set_verdicts(self._verdicts)
        elif self._is_tiles():
            self.tiles.set_verdicts(self._verdicts)
        self._refresh_judge_table(payload)
        self._sync_detail()

    def _scope_summary(self, t):
        """选中任务的配置摘要：不看运行状态，只说"这块在监测什么"。"""
        c = (t or {}).get('checks') or {}
        parts = []
        if (c.get(KIND_FREEZE) or {}).get('on'):
            parts.append('卡死 D=%ds' % int((c.get(KIND_FREEZE) or {}).get('D', 121)))
        if (c.get(KIND_STATE) or {}).get('on'):
            s = c.get(KIND_STATE) or {}
            if s.get('mode') == 'ref':
                ref = (s.get('ref') or '').strip()
                name = os.path.basename(ref) if ref else ''
                parts.append('状态 与参考图比对（允许差异 %.2f%s）'
                             % (float(s.get('ref_threshold', 0.25)),
                                ('，%s' % name) if name else '，待上传图'))
            elif s.get('mode') == 'appear':
                # 外观基线不挑颜色，摘要里就别再写"期望投入"——那是颜色判别的口径，
                # 写着会让人以为它还在按绿/红判。
                head = '状态 外观基线' if s.get('base') else '状态 外观（待学基线）'
                kw = (s.get('hint_keyword') or '').strip()
                if kw:
                    head += '＋文字「%s」' % (kw if len(kw) <= 8 else kw[:7] + '…')
                if s.get('use_ref'):
                    head += '＋图片' if (s.get('ref') or '').strip() else '＋图片（待上传）'
                parts.append('%s D=%ds' % (head, int(s.get('D', 30))))
            else:
                parts.append('状态 期望%s（按颜色，D=%ds）'
                             % (s.get('expect', '投入'), int(s.get('D', 30))))
        if (c.get(KIND_TEXT) or {}).get('on'):
            x = c.get(KIND_TEXT) or {}
            if x.get('mode', 'template') == 'ocr':
                kw = (x.get('keyword') or '').strip().replace('|', '｜')
                if len(kw) > 30:
                    kw = kw[:29] + '…'
                parts.append('文字「%s」OCR' % (kw or '待填关键字'))
            else:
                parts.append('文字 模板比对' if x.get('template') else '文字 待取模板')
        if not parts:
            return '未勾选判据（这块不参与判定）'
        # 不再加"监测项："前缀：这枚标签就排在任务名后面，分组框标题也写着
        # "任务与判定"，前缀纯属重复；而这块面板要和底部另外两栏分宽度，
        # 一个前缀就吃掉六十多像素（实测会截成"监测项：卡死 D="）。
        # 分隔符同理换半角的" · "，比全角竖线省一半宽度。
        return ' · '.join(parts)

    def _sync_detail(self):
        tid = self.selected
        t = self._task(tid) if tid else None
        if not t:
            self.lbl_name.setText('未选择任务')
            self.lbl_kind.setText('')
            self.lbl_state.hide()
            self.lbl_scope.setText('')
            self.btn_cfg_sel.setEnabled(False)
            self.btn_locate.setEnabled(False)
            self.lbl_detail.setText('选择一行任务查看实时指标')
            self.bar.setValue(0)
            self._refresh_text_panel()
            return
        self.lbl_state.show()
        self.btn_cfg_sel.setEnabled(True)
        self.btn_locate.setEnabled(True)
        self.lbl_name.setText(t.get('name') or t['id'])
        self.lbl_scope.setText(self._scope_summary(t))
        kinds = checks_on(t)
        self.lbl_kind.setText(' + '.join(CHECK_SHORT.get(k, k) for k in kinds) or '未勾选')

        v = self._verdicts.get(tid)
        if not v:
            self.lbl_state.setText('初始化')
            self.lbl_state.setStyleSheet(badge_style())
            self.lbl_detail.setText('等待采样…')
            self.bar.setValue(0)
            self._refresh_text_panel()
            return

        text, color = verdict_style(v)
        self.lbl_state.setText(text)
        self.lbl_state.setStyleSheet(badge_style(color))

        # 一行摘要：只写"主判据"那句，全部判据的明细在播报表里逐行看得到，
        # 这里再铺一屏多行会把画面挤小。
        primary = v.get('primary')
        pv = (v.get('checks') or {}).get(primary) or {}
        self.lbl_detail.setText(' '.join(str(pv.get('detail') or '').split()) or '—')

        pct = 0
        if primary == KIND_FREEZE:
            # D 在任务上（V8 起），不再读全局 D_default——那个值已经删了。
            D = float((t.get('checks') or {}).get(KIND_FREEZE, {}).get('D') or 121)
            pct = int(min(100, pv.get('silence', 0) / max(1.0, D) * 100))
        else:
            pct = int(min(100, pv.get('ratio', 0) * 100))
        self.bar.setValue(pct)
        if v.get('healthy') is False:
            bar_color = '#D24B4A'
        elif pct > 60:
            bar_color = '#C99A2E'
        else:
            bar_color = '#2E9E5B'
        self.bar.setStyleSheet('QProgressBar{background:#F0F1F3;border:0;border-radius:3px;}'
                               'QProgressBar::chunk{background:%s;border-radius:3px;}'
                               % bar_color)
        self._refresh_text_panel()

    # ------------------------------------------------------------------
    # 画面下方的"任务判定播报"与"框内文字"
    # ------------------------------------------------------------------
    def _judge_stamp(self, sample_t):
        """判定时刻：回放显示视频内时刻，实时显示钟点。"""
        if sample_t is None:
            return '—'
        if not self.playbar.isHidden():
            return self._fmt_sec(sample_t)
        return time.strftime('%H:%M:%S', time.localtime(sample_t))

    def _reset_judge_rows(self):
        """任务增删后重建播报表（行号映射失效，下一次判定会重新铺）。"""
        self._judge_rows = {}
        if hasattr(self, 'tbl_judge'):
            self.tbl_judge.setRowCount(0)

    def _judge_result(self, v):
        """一行播报的"结果"：(文字, 颜色)。无异常就明确写"无异常"。"""
        if not v:
            return ('等待采样', '#6B7280')
        if not v.get('enabled', True):
            return ('已停用', '#8A8F98')
        detail = ' '.join(str(v.get('detail') or '').split())
        healthy = v.get('healthy')
        if healthy is True:
            return ('无异常', '#126B4A')
        if healthy is False:
            return ('异常：' + (detail or v.get('label') or ''), '#B32B34')
        return ('待定：' + (detail or v.get('label') or '采样中'), '#895700')

    def _refresh_judge_table(self, payload):
        """每到判定时间点刷新一遍：任务 / 判据 / 判定时刻 / 结果。

        只放在内存里，不落盘——用户明确要求"异常在日志里体现即可"。
        """
        tasks = payload.get('tasks') or {}
        ids = [t['id'] for t in active_tasks(self.cfg) if t['id'] in tasks]
        if len(ids) != len(self._judge_rows):
            self._reset_judge_rows()
        self.tbl_judge.setUpdatesEnabled(False)
        try:
            for tid in ids:
                v = tasks.get(tid) or {}
                row = self._judge_rows.get(tid)
                if row is None:
                    row = self.tbl_judge.rowCount()
                    self.tbl_judge.insertRow(row)
                    self._judge_rows[tid] = row
                    head = QTableWidgetItem(v.get('name') or tid)
                    head.setData(Qt.UserRole, tid)
                    self.tbl_judge.setItem(row, 0, head)
                    for c in (1, 2, 3):
                        self.tbl_judge.setItem(row, c, QTableWidgetItem(''))
                self.tbl_judge.item(row, 0).setText(v.get('name') or tid)
                self.tbl_judge.item(row, 0).setToolTip(v.get('name') or tid)
                kinds = v.get('kinds') or []
                self.tbl_judge.item(row, 1).setText(
                    ' + '.join(CHECK_SHORT.get(k, k) for k in kinds) or '—')
                # 其他任务到期时会一起收到慢任务的旧结论，不能冒充本次采样。
                self.tbl_judge.item(row, 2).setText(self._judge_stamp(v.get('sample_t')))
                res, color = self._judge_result(v)
                cell = self.tbl_judge.item(row, 3)
                cell.setText(res)
                # 结果列在 3 行宽的表格里必然显示不全（"异常：变化率 0.000 静默 125s
                # 距报警 0s ｜ 模板相似度 0.312…"），把全文挂到悬浮提示上。
                cell.setToolTip(res)
                cell.setForeground(QColor(color))
                bg = QColor('#E8F0FA' if tid == self.selected else '#FFFFFF')
                for c in range(4):
                    self.tbl_judge.item(row, c).setBackground(bg)
        finally:
            self.tbl_judge.setUpdatesEnabled(True)

    @staticmethod
    def _fmt_age(sec):
        sec = max(0, int(round(float(sec or 0))))
        if sec < 60:
            return '%d 秒' % sec
        if sec < 3600:
            return '%d 分 %d 秒' % (sec // 60, sec % 60)
        return '%d 小时 %d 分' % (sec // 3600, (sec % 3600) // 60)

    def _selected_evidence(self):
        """选中任务可用的"文字证据"：优先卡死抽的那份，再退回文字判据。"""
        v = self._verdicts.get(self.selected) or {}
        checks = v.get('checks') or {}
        for kind in (KIND_FREEZE, KIND_TEXT):
            c = checks.get(kind) or {}
            ev = c.get('evidence') or {}
            if ev.get('lines') or ev.get('text'):
                return ev, kind, c
        for kind in (KIND_TEXT,):
            c = checks.get(kind) or {}
            txt = c.get('text') or c.get('value') or ''
            if txt.strip():
                return ({'lines': [ln for ln in str(txt).splitlines() if ln.strip()],
                         'text': txt, 'readable': True, 'age': 0.0,
                         'note': '来自%s判据' % KIND_LABELS.get(kind, kind),
                         'pending': False, 'changed': False}, kind, c)
        return {}, None, {}

    def _refresh_text_panel(self):
        ev, kind, c = self._selected_evidence()
        if not ev:
            self.lbl_text_meta.setText('暂无区域文字')
            self.lbl_text_meta.setStyleSheet('')
            if self.txt_snapshot.toPlainText():
                self.txt_snapshot.setPlainText('')
            return
        lines = [str(x) for x in (ev.get('lines') or []) if str(x).strip()]
        if not lines and ev.get('text'):
            lines = [ln for ln in str(ev['text']).splitlines() if ln.strip()]
        note = ev.get('note') or ''
        if ev.get('readable'):
            bits = ['文字已 %s 未变' % self._fmt_age(ev.get('age'))]
            if ev.get('pending'):
                bits.append('新读数待确认')
            if note:
                bits.append(note)
            self.lbl_text_meta.setText('　·　'.join(bits))
            self.lbl_text_meta.setStyleSheet('color:#6B7280;')
        else:
            self.lbl_text_meta.setText('未读到文字：%s（判定照旧按像素帧差走）'
                                       % (note or '画面太糊或区域不对'))
            self.lbl_text_meta.setStyleSheet('color:#895700;')
        body = '\n'.join(lines)
        if self.txt_snapshot.toPlainText() != body:
            self.txt_snapshot.setPlainText(body)

    def on_health(self, h):
        self.status_right.setText('采集：%d×%d · %.1f fps · 延迟 %.1fs'
                                  % (h['w'], h['h'], h['fps'], h['age']))

    # ==================================================================
    # 事件与日志
    # ==================================================================
    def on_event(self, ev):
        ev = dict(ev or {})
        if ev.get('source') == 'replay':
            ev['scope_label'] = '回放演练'
            if 'media_t' in ev:
                ev['text'] = '视频 %s 秒：%s' % (ev['media_t'], ev['text'])
            self._record(ev)
            return
        # 事件打上"来自哪套任务"：日志文件仍然一天一个、两套共用，
        # 靠这一列分辨是 USB 信号还是桌面监视报的。任务事件按 task_id
        # 反查（比按当前模式更准：切模式那一刻迟到的告警不会被归错），
        # 非任务事件（启动/停止/设置变更）用当前模式。
        if not ev.get('scope_label'):
            self._stamp_scope(ev)
        # 严重事件先定好"确认用的键"：日志表的确认列和未确认清单必须用同一个键，
        # 否则会出现"清单里明明有，表里却显示已确认"的错位。
        if ev.get('level') == '严重':
            ev.setdefault('day', time.strftime('%Y-%m-%d'))
            ev['_key'] = self._ack_key(ev)
        self._record(ev)
        level = ev.get('level', '信息')
        if ev.get('kind') == 'device':
            self._source_offline = level == '警告'
            self._refresh_badge()
        if level == '严重':
            # 先登记"未确认"，再决定弹不弹窗：弹窗被直接叉掉、或用户根本没看，
            # 这条告警也要留在下面的日志表里等确认，不能跟着窗口一起消失。
            self._pending_add(ev)
            self.notifier.notify(ev)  # 是否重推由 repeat_push 决定，与重复弹窗无关。
            repopup = bool((self.cfg.get('notify') or {}).get('repopup', True))
            if ev.get('repeat'):
                # 同一个异常还在持续、且已到"下一次报警间隔"：托盘转红、横幅刷新；
                # 未确认时按设置再弹一次窗——弹窗只有一个实例，新内容直接覆盖旧的，
                # 里面会写清"当前共几条未确认"（见 AlarmDialog.set_pending）。
                self._set_tray_icon('#D24B4A')
                if not repopup:
                    self._banner('【持续】%s：%s' % (ev.get('task', ''),
                                                    ev.get('text', '')), warn=False)
                    return
                self._alarm(ev, repeat=True)
            else:
                self._alarm(ev)
        elif level == '警告':
            if ev.get('kind') == 'device':
                self._clear_sample(ev['text'])
                self.status_right.setText(ev['text'])
            self._banner('【警告】%s：%s' % (ev.get('task', ''), ev.get('text', '')), warn=True)
        elif level == '恢复':
            if ev.get('kind') == 'device':
                self._banner('【采集恢复】' + ev['text'], warn=True)
                return
            self._set_tray_icon('#2E9E5B' if (self.worker is not None
                                              and self.worker.isRunning()) else '#8A8F98')
            self._banner('【恢复】%s：%s' % (ev.get('task', ''), ev.get('text', '')), warn=True)
            ledger.apply_event(self._pending, self._acked, ev)
            self._refresh_pending_ui()

    # ------------------------------------------------------------------
    def _pending_add(self, ev):
        ledger.apply_event(self._pending, self._acked, ev)
        self._refresh_pending_ui()

    def _pending_list(self, exclude=None):
        out = []
        for k, it in self._pending.items():
            if exclude is not None and k == exclude:
                continue
            ev = dict(it.get('ev') or {})
            ev['n'] = int(it.get('n', 1) or 1)
            ev['state'] = it.get('state') or '待确认'
            out.append(ev)
        out.reverse()  # 按最后一次写入排序，不能用跨日的时分秒排序。
        return out

    def _refresh_pending_ui(self):
        """刷新"未确认 N 条"提示、日志表的确认列、以及弹窗里的历史清单。"""
        n = len(self._pending)
        if self.ck_only_unacked.isChecked():
            # 一轮告警只显示一行；确认后自动补入较早的未结项。
            self.table.setRowCount(0)
            for key in reversed(list(islice(reversed(self._pending), 500))):
                self._log_row(self._pending[key]['ev'])
        if self._log_incomplete:
            self.lbl_pending.setText('日志不全 · %d' % n)
            self.lbl_pending.setStyleSheet('color:#B3261E;font-weight:700;')
            self.lbl_pending.setToolTip('仅显示已读取的告警。请检查日志目录权限和文件占用后重启。')
        elif n:
            self.lbl_pending.setText('待确认 %d 条' % n)
            self.lbl_pending.setStyleSheet('color:#B3261E;font-weight:700;')
            self.lbl_pending.setToolTip(
                '共 %d 条未确认，含跨日和已恢复的告警。勾选“未确认”查看最近 500 条。' % n)
        else:
            self.lbl_pending.setText('无待确认告警')
            self.lbl_pending.setStyleSheet('color:#516779;')
            self.lbl_pending.setToolTip('没有待确认的告警')
        for r in range(self.table.rowCount()):
            it0 = self.table.item(r, LOG_COL_TIME)
            it1 = self.table.item(r, LOG_COL_LEVEL)
            cell = self.table.item(r, LOG_COL_ACK)
            if cell is None:
                continue
            key = it0.data(Qt.UserRole) if it0 is not None else None
            level = it1.text() if it1 is not None else ''
            f = QFont(cell.font())
            if key == ('replay',):
                cell.setText('演练')
            elif level != '严重':
                cell.setText('—')
                cell.setForeground(QColor('#9CA3AF'))
                f.setBold(False)
                cell.setToolTip('')
            elif key in self._pending:
                cell.setText('未确认')
                cell.setForeground(QColor('#B3261E'))
                f.setBold(True)
                item = self._pending[key]
                cell.setToolTip('%s，共提醒 %d 次。点击确认并记录到日志。'
                                % (item['state'], item['n']))
            else:
                cell.setText('已确认')
                cell.setForeground(QColor('#6B7280'))
                f.setBold(False)
                cell.setToolTip('')
            cell.setFont(f)
        if self.alarm_dlg.isVisible():
            current = self._ack_key(self.alarm_dlg._ev)
            if current[3] and current not in self._pending:
                self.alarm_dlg.dismiss()
            else:
                self.alarm_dlg.set_pending(self._pending_list(exclude=current), total=n)
        # 托盘状态点跟着"还有没有未确认告警"走：确认完最后一条就该回到绿/灰，
        # 不能因为曾经报过一次就永远红着。
        if getattr(self, 'tray', None) is not None:
            if self._pending:
                self._set_tray_icon('#D24B4A')
            else:
                running = self.worker is not None and self.worker.isRunning()
                self._set_tray_icon('#2E9E5B' if running else '#8A8F98')

    def _apply_log_filter(self, *_args):
        if not self.ck_only_unacked.isChecked():
            self.table.setRowCount(0)
            for ev in self._recent:
                self._log_row(ev)
        self._refresh_pending_ui()

    def _confirm_keys(self, keys):
        keys = list(dict.fromkeys(k for k in keys if k in self._pending))
        if not keys:
            self._toast('没有可确认的告警：请先选中未确认的告警')
            return 0
        count = 0
        for key in keys:
            ev = self._pending[key]['ev']
            ack = {field: ev.get(field, '') for field in
                   ('task', 'task_id', 'kind', 'incident', 'scope', 'scope_label')}
            ack.update(time=time.strftime('%H:%M:%S'), level='信息', action='ack',
                       text='值班已确认：%s' % ev['text'], shot='')
            # 先落盘再撤销待确认，写入失败的条目允许原样重试。
            if not self._record(ack):
                break
            ledger.apply_event(self._pending, self._acked, ack)
            count += 1
        self._refresh_pending_ui()
        if count == len(keys):
            self._toast('已确认 %d 条告警（已记入日志）' % count)
        else:
            self._toast('已确认 %d 条，其余未写入日志，请检查目录权限和磁盘空间后重试' % count)
        return count

    def _confirm_selected(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        keys = []
        for r in rows:
            it = self.table.item(r, LOG_COL_TIME)
            k = it.data(Qt.UserRole) if it is not None else None
            if k in self._pending:
                keys.append(k)
        self._confirm_keys(keys)

    def _confirm_all(self):
        self._confirm_keys(list(self._pending))

    def _focus_pending(self):
        """弹窗里点"查看未确认告警"：回到主界面的日志区并只显示未确认的。"""
        if self.alarm_dlg.isVisible():
            self.alarm_dlg.dismiss()
        self._show_normal()
        if not self._pending:
            self._toast('当前没有未确认的告警')
            return
        self.ck_only_unacked.setChecked(True)
        self.log_box.setFocus()
        self.table.scrollToTop()
        self._toast('已筛出 %d 条未确认告警：点最后一列确认' % len(self._pending))

    def _stamp_scope(self, ev):
        """给事件补上"来自哪套任务"，落盘日志第 6 列与界面"模式"列都用它。

        任务事件按 task_id 反查（比按当前模式更准：切模式那一刻迟到的
        告警不会被归错）；非任务事件（启动/停止/设置变更）用当前模式。
        """
        t = self._task(ev.get('task_id') or '')
        scope = ev.get('scope') or (task_scope(t) if t is not None else current_scope(self.cfg))
        ev['scope'] = scope
        ev['scope_label'] = SCOPE_TEXT.get(scope, '')
        return ev

    def _record(self, ev):
        """写界面表格 + 落盘（按天分文件）。所有事件都走这里。"""
        ev = dict(ev or {})
        if not ev.get('scope_label') and ev.get('action') != 'ack':
            self._stamp_scope(ev)
        # 界面由独立定时器分批维护，不让首条告警等待目录清理。
        saved = bool(self.event_store.append(ev, maintain=False))
        if not saved:
            if ev.get('action') == 'ack':
                return False
            self.status_right.setText('日志未保存，请在设置中核对本机专用目录、权限和磁盘空间')
        self._recent.append(ev)
        if not self.ck_only_unacked.isChecked():
            self._log_row(ev)
        self._refresh_log_hint()
        return saved

    def _maintain_store(self):
        if self.event_store.maintain(budget=0.010) is None:
            self._maintenance_timer.start(20)
            return
        self._refresh_log_hint()
        self._maintenance_timer.start(60000)

    def _refresh_log_hint(self):
        self.status_maintenance.setText(self.event_store.cleanup_error)
        self.status_maintenance.setVisible(bool(self.event_store.cleanup_error))
        keep = self.event_store.keep_days
        abs_path = self.event_store.today_path()
        size = ''
        try:
            path = self.event_store.log_path()
            if path.exists():
                size = '　·　%.1f KB' % (path.stat().st_size / 1024.0)
        except (OSError, evidence.EvidenceError):
            size = ' · 日志不可用'
        # 文字留在 label 里（自动化测试要能读到今天几条 + 路径），但 label 本身隐藏，
        # 免得四百来像素宽的一行里再挤一个"今天 N 条"。
        self.lbl_log.setText('近期 %d 条%s　%s' % (len(self._recent), size,
                                                  os.path.basename(abs_path)))
        self.lbl_log.setToolTip('近期 %d 条%s\n今天的日志文件：%s\n保留 %d 天'
                                % (len(self._recent), size, abs_path, keep))

    def _load_today_log(self, limit=200):
        """顺序还原全部留存日志的未结事项，既不重报也不改写旧文件。"""
        self._pending, self._acked, self._recent, self._log_incomplete = ledger.restore(
            self.event_store, limit)
        self._apply_log_filter()
        self._refresh_log_hint()

    def _open_log_dir(self):
        try:
            d = self.event_store.log_folder()
            if not d.is_dir():
                self._toast('尚无日志目录，首次写入日志时将自动创建')
                return
            os.startfile(d)
        except (OSError, evidence.EvidenceError):
            self._toast('无法打开日志目录，请核对本机目录和权限')

    def _open_today_log(self):
        try:
            path = self.event_store.log_path()
            if not path.exists():
                self._toast('今天的日志还没有内容；开始监测后会自动写入')
                return
            os.startfile(path)
        except (OSError, evidence.EvidenceError):
            self._toast('无法打开日志文件，请核对本机目录和权限')

    def _log_row(self, ev):
        """插一行日志。严重级附带确认状态（在第 5 列，点一下就确认）。"""
        level = ev.get('level', '信息')
        fg, bg = LEVEL_STYLE.get(level, ('#1F2430', '#FFFFFF'))
        row = 0
        self.table.insertRow(row)
        scope_text = ev.get('scope_label') or SCOPE_TEXT.get(
            ev.get('scope') or '', '')
        task_name = ev.get('task', '')
        # 模式作为任务列前缀：这一栏本来就窄，独立一列会把"说明"挤没
        task_text = ('%s · %s' % (scope_text, task_name)
                     if scope_text and task_name else (task_name or scope_text))
        stamp = ev.get('time', '')
        if ev.get('day') and ev['day'] != self.event_store.today():
            stamp = '%s %s' % (ev['day'][5:], stamp)
        values = [stamp, level, task_text, ev.get('text', ''), '—']
        key = ev.get('_key')
        if scope_text == '回放演练':
            values[-1] = '演练'
            key = ('replay',)
        elif key is None and level == '严重':
            key = self._ack_key(ev)
        for col, text in enumerate(values):
            item = QTableWidgetItem(str(text))
            item.setForeground(QColor(fg))
            item.setBackground(QColor(bg))
            if col == LOG_COL_LEVEL:
                f = QFont(item.font())
                f.setBold(True)
                item.setFont(f)
            if col == LOG_COL_TASK and not scope_text:
                item.setToolTip(task_name)
            if col == LOG_COL_TASK and scope_text:
                # 列宽固定，名字长了会省略——完整信息放 tooltip
                item.setToolTip('%s（来自%s采集模式）' % (task_name or '—',
                                                          scope_text))
            # 时间列存"确认用的键"，说明列存截图路径（双击打开用）。
            # 两者不能混在同一列：早前所有列都存了截图路径，加了确认列之后
            # 就分不清点的是截图还是确认键了。
            if col == LOG_COL_TIME and key is not None:
                item.setData(Qt.UserRole, key)
            if col == LOG_COL_TEXT and ev.get('shot'):
                item.setData(Qt.UserRole, ev['shot'])
            self.table.setItem(row, col, item)
        tip = str(values[LOG_COL_TEXT])
        if ev.get('shot'):
            tip += '\n双击查看现场截图'
        self.table.item(row, LOG_COL_TEXT).setToolTip(tip)
        while self.table.rowCount() > 500:
            self.table.removeRow(self.table.rowCount() - 1)
        self.table.scrollToTop()

    def _alarm(self, ev, repeat=False):
        """严重告警：横幅、托盘、提示音、外部推送，外加弹窗。

        repeat=True 表示"同一异常到点又提醒一次"：横幅在 on_event 里已经刷过，
        这里只负责把弹窗内容换成最新的（覆盖旧窗，不叠窗）。
        """
        text = '【%s】%s：%s' % (ev.get('level', '报警'), ev.get('task', ''),
                               ev.get('text', ''))
        if not repeat:
            self._banner(text, warn=False)

        notify = self.cfg.get('notify') or {}
        if notify.get('tray', True) and self.tray is not None:
            self.tray.showMessage('AGC 盯屏守护 · 报警', text,
                                  QSystemTrayIcon.Critical, 15000)
        self._set_tray_icon('#D24B4A')
        if notify.get('sound', True):
            try:
                QApplication.beep()
            except Exception:
                pass
        if notify.get('popup', True):
            # 已确认过的同一条异常不再弹第二次（横幅、托盘、群消息照旧），
            # 否则值班点完"确认"，下一轮采样又把同一个窗子弹回来，跟没关一样。
            # 未确认的则由"下一次报警间隔"控制重复弹窗的疏密。
            if self._ack_key(ev) in self._acked:
                return
            pm = None
            directory = self.event_store.snap_dir
            if ev.get('shot'):
                try:
                    pm = QPixmap(evidence.checked_shot(ev['shot'], directory, managed_only=True))
                except (OSError, evidence.EvidenceError):
                    self._toast('截图不可用，请核对本机截图目录')
            # 弹窗里顺便列出其它未确认的告警：窗口被直接叉掉也不至于丢掉历史
            me = self._ack_key(ev)
            others = self._pending_list(exclude=me)
            total = len(self._pending)
            self.alarm_dlg.set_avoid_rects(self._desk_region_rects())
            self.alarm_dlg.set_pending(others, total=total)
            self.alarm_dlg.show_alarm(ev, pm, snap_dir=directory)

    _ack_key = staticmethod(ledger.ack_key)

    def _on_alarm_acked(self, ev):
        key = self._ack_key(ev)
        if key in self._pending:  # 测试台联动弹窗不登记，也不写正式确认。
            self._confirm_keys([key])

    def _banner(self, text, warn=False):
        style = ('background:#FDF4E3;color:#854F0B;border:1px solid #EED9A8;'
                 if warn else 'background:#FDEDED;color:#A32D2D;border:1px solid #F3C4C4;')
        self.banner.setStyleSheet(style + 'border-radius:4px;padding:8px 12px;'
                                         'font-weight:500;')
        self.banner.setText(text.replace('\n', ' ｜ '))
        self.banner.setVisible(True)
        self._banner_timer.start(30000)

    def _open_shot(self, row, col):
        if col == LOG_COL_ACK:
            return                     # 最后一列是确认，双击不开截图
        item = self.table.item(row, LOG_COL_TEXT)
        shot = item.data(Qt.UserRole) if item is not None else None
        if shot:
            try:
                os.startfile(evidence.checked_shot(shot, self.event_store.snap_dir))
            except (OSError, evidence.EvidenceError):
                self._toast('无法打开截图，请核对截图是否在当前本机存证目录')

    def _toast(self, text):
        self.statusBar().showMessage(text, 4000)

    # ==================================================================
    # 设置
    # ==================================================================
    def open_testbench(self):
        """打开独立功能测试台：内置模拟画面 + 三类故障开关，无需外部设备。"""
        if self._test_dlg is None:
            self._test_dlg = TestDialog(main=self)
            self._test_dlg.setWindowIcon(app_icon())
        self._test_dlg.show()
        self._test_dlg.raise_()
        self._test_dlg.activateWindow()
        self._toast('测试台已打开：先用内置画面走一遍演示，再切到"我的任务配置"验证现场区域')

    def open_shots(self):
        """独立"报警截图"窗口：按时间倒序看现场画面，可打开、可删到回收站。"""
        if getattr(self, '_shots_dlg', None) is None:
            self._shots_dlg = ShotsDialog(self.event_store, self.cfg.get('tasks') or [],
                                          parent=self)
            self._shots_dlg.setWindowIcon(app_icon())
            self._shots_dlg.deleted.connect(self._on_shots_deleted)
        self._shots_dlg.reload()
        self._shots_dlg.show()
        self._shots_dlg.raise_()
        self._shots_dlg.activateWindow()

    def _on_shots_deleted(self, n):
        self._toast('已删除 %d 张报警截图（在 Windows 回收站里可以还原）' % n)

    def open_settings(self):
        dlg = SettingsDialog(self.cfg, autostart=self._autostart_exists(),
                             cfg_path=self.cfg_path, parent=self,
                             save_inline=self._apply_settings)
        if dlg.exec() == QDialog.Accepted:
            self._apply_settings(dlg.result_cfg(), dlg.autostart)

    def _apply_settings(self, cfg, autostart=None):
        previous = self.cfg
        old_src, new_src = previous['source'], cfg['source']
        changed = _capture_key(old_src) != _capture_key(new_src)
        if changed:
            # 旧线程、排队的信号和预取画面都不能进入新的坐标系。
            if self.stop() is False:
                return False
        stale = _disable_moved_tasks(cfg, old_src['screen'])
        old_cd = int(previous['notify']['cooldown'])
        new_cd = int(cfg['notify']['cooldown'])
        if new_cd != old_cd:
            for t in cfg['tasks']:
                if int(t.get('cooldown', old_cd) or old_cd) == old_cd:
                    t['cooldown'] = new_cd

        self.cfg = cfg
        if not self._save_cfg():
            self.cfg = previous
            self._refresh_capture_panel()
            return False
        if previous['store'] != self.cfg['store']:
            self.event_store = self._make_store()
            self._maintenance_timer.start(0)
        if previous['store']['dir'] != self.cfg['store']['dir']:
            self.alarm_dlg.clear_shot('截图目录已更换，原图保留在旧目录')
            if self._shots_dlg is not None:
                self._shots_dlg.store = self.event_store
                self._shots_dlg.reload()
        self.notifier.set_config(self.cfg)
        if autostart is not None:
            self._apply_autostart(autostart)
        if previous['store']['log_dir'] != self.cfg['store']['log_dir']:
            self._load_today_log()
        else:
            self._refresh_log_hint()
        self._apply_self_hide()
        if changed:
            self._switch_scope('采集来源已更换，请核对区域后点「开始监测」')
            QTimer.singleShot(200, lambda: self._auto_preview(force=True))
        else:
            if any(previous[k] != self.cfg[k] for k in ('tasks', 'timing', 'judge', 'store')):
                self._push_config()
            self._refresh_capture_panel()
            self._set_view(self._view_for_context())
            self._toast('设置已保存')
        if stale:
            self._banner('抓取目标已改变，已停用 %d 个位置失效的桌面任务。'
                         '请重新框选，或核对位置后再启用。' % stale, warn=True)
        return True

    # ------------------------------------------------------------------
    @staticmethod
    def _startup_dir():
        return os.path.join(os.environ.get('APPDATA', ''),
                            'Microsoft', 'Windows', 'Start Menu', 'Programs', 'Startup')

    @classmethod
    def _autostart_bat(cls):
        return os.path.join(cls._startup_dir(), 'AGC盯屏守护.bat')

    def _autostart_exists(self):
        return os.path.exists(self._autostart_bat())

    def _apply_autostart(self, want):
        path = self._autostart_bat()
        try:
            if want and not os.path.exists(path):
                if not os.path.isdir(os.path.dirname(path)):
                    raise IOError('找不到 Windows 启动目录')
                script = ('@echo off\r\ncd /d "%s"\r\n'
                          'start "" "%s" -m agc_watch.gui\r\n'
                          % (ROOT, os.path.join(ROOT, '.venv', 'Scripts', 'pythonw.exe')))
                with open(path, 'w', encoding='gbk') as f:
                    f.write(script)
            elif not want and os.path.exists(path):
                os.remove(path)
        except Exception as exc:
            QMessageBox.warning(self, '开机自启设置失败', str(exc))

    # ------------------------------------------------------------------
    def _show_normal(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _quit(self):
        if self._exiting:
            return True
        if self._test_dlg is not None and not self._test_dlg.close():
            self._show_normal()
            self._toast('测试台判据尚未退出，请稍后重试退出')
            return False
        if self.stop() is False:
            self._show_normal()
            return False
        warm = getattr(self, '_ocr_warm_thread', None)
        if warm is not None and warm.is_alive():
            warm.join(3.0)
            if warm.is_alive():
                self._show_normal()
                self._toast('文字识别仍在初始化，请稍后重试退出')
                return False
        # quit 可能再次向主窗口发送 close，不能二次收尾或把退出当作人工确认。
        self._exiting = True
        self._maintenance_timer.stop()
        self._notify_timer.stop()
        pending = self.notifier.webhook.stop()
        self._watch_notify()
        if pending:
            self._record({'time': time.strftime('%H:%M:%S'), 'level': '警告',
                          'task': '外部通知', 'shot': '',
                          'text': '退出时仍有 %d 条外部通知未获回执' % pending})
        self.frames.clear()
        self.alarm_dlg.dismiss()
        if self.tray is not None:
            self.tray.hide()
        QApplication.quit()
        return True

    def _set_tray_icon(self, color, tip=''):
        """托盘图标换成"应用图标 + 状态点"，并把状态写进悬浮提示。

        小图标上状态点只有几个像素，光看颜色不一定分得清，
        所以颜色之外再把"运行中 / 已停止 / 有未确认告警"写进 tooltip。
        """
        if self.tray is None:
            return
        n = len(self._pending)
        if n:
            color = '#D24B4A'
        elif color == '#D24B4A':
            color = '#2E9E5B' if self.worker and self.worker.isRunning() else '#8A8F98'
        self.tray.setIcon(tray_icon(color))
        if color == '#D24B4A':
            state = '有未确认告警' + ('（%d 条）' % n if n else '')
        elif color == '#2E9E5B':
            state = '监测中'
        else:
            state = '已停止'
        self.tray.setToolTip('AGC 盯屏守护 · %s' % '　·　'.join(
            [x for x in (tip, state) if x]))

    def closeEvent(self, ev):
        if not self._exiting and self.tray is not None and self.tray.isVisible():
            self.hide()
            self.tray.showMessage('AGC 盯屏守护', '已最小化到系统托盘，双击图标可恢复',
                                  QSystemTrayIcon.Information, 3000)
            ev.ignore()
        elif self._quit():
            ev.accept()
        else:
            ev.ignore()
