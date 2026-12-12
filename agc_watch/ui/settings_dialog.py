# -*- coding: utf-8 -*-
"""全局设置弹窗：采集来源、判据参数、通知通道、系统选项。

早前这些参数直接摊在主界面上，占地方且容易误改。现在收进一个弹窗，
主界面只留"任务 + 状态 + 日志"，和参考界面的"全局设置"一致。
"""

import copy
import os
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QSpinBox,
                               QStackedWidget, QTabWidget, QVBoxLayout,
                               QWidget)

from ..source import SOURCE_TYPES

RESOLUTIONS = [('1280 x 720', (1280, 720)), ('1920 x 1080', (1920, 1080)),
               ('2560 x 1440', (2560, 1440)), ('3840 x 2160', (3840, 2160))]


def _hint(text):
    lab = QLabel(text)
    lab.setObjectName('hint')
    lab.setWordWrap(True)
    return lab


class SettingsDialog(QDialog):
    def __init__(self, cfg, autostart=False, cfg_path='', parent=None):
        super(SettingsDialog, self).__init__(parent)
        self.setWindowTitle('全局设置')
        self.setMinimumWidth(520)
        self.cfg = copy.deepcopy(cfg)
        self.autostart = bool(autostart)
        self.cfg_path = cfg_path
        self._build()
        self._load()

    # ------------------------------------------------------------------
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(8)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._page_source(), '采集来源')
        self.tabs.addTab(self._page_judge(), '判据参数')
        self.tabs.addTab(self._page_notify(), '通知')
        self.tabs.addTab(self._page_system(), '系统')
        root.addWidget(self.tabs, 1)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText('保存')
        btns.button(QDialogButtonBox.Ok).setObjectName('primary')
        btns.button(QDialogButtonBox.Cancel).setText('取消')
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    # ------------------------------------------------------------------
    def _page_source(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)

        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_src = QComboBox()
        for key, label in SOURCE_TYPES:
            self.cmb_src.addItem(label, key)
        self.cmb_src.currentIndexChanged.connect(self._on_src_changed)
        form.addRow('来源类型', self.cmb_src)
        lay.addLayout(form)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._page_usb())
        self.stack.addWidget(self._page_screen())
        self.stack.addWidget(self._page_replay())
        self.stack.addWidget(self._page_stream())
        self.stack.addWidget(self._page_external())
        lay.addWidget(self.stack)
        lay.addWidget(_hint('判据按采样周期取帧，与帧率无关。'))
        lay.addStretch(1)
        return w

    def _page_usb(self):
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(8)
        self.sp_usb_index = QSpinBox()
        self.sp_usb_index.setRange(0, 9)
        form.addRow('摄像头序号', self.sp_usb_index)
        self.cmb_usb_res = QComboBox()
        for label, val in RESOLUTIONS:
            self.cmb_usb_res.addItem(label, val)
        form.addRow('分辨率', self.cmb_usb_res)
        self.sp_usb_fps = QSpinBox()
        self.sp_usb_fps.setRange(5, 60)
        self.sp_usb_fps.setSuffix(' fps')
        form.addRow('采集帧率', self.sp_usb_fps)
        form.addRow('', _hint('USB 2.0 线材请选 1280x720 或降低帧率，否则会掉帧；'
                              '驱动不支持锁曝光时，判据会自动做减均值归一化兜底。'))
        return w

    def _page_screen(self):
        """桌面来源：只放"换显示器/换抓取范围"这类不常改的东西。

        区域的增删在**主界面右侧「采集」**里做——那里改完立刻能在画面上看到，
        不用"打开弹窗 → 框 → 保存 → 关窗"绕一圈。这里只显示当前有几块。
        """
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)

        form = QFormLayout()
        form.setSpacing(8)
        self.sp_scr_index = QSpinBox()
        self.sp_scr_index.setRange(0, 7)
        form.addRow('显示器序号', self.sp_scr_index)

        self.cmb_scr_mode = QComboBox()
        self.cmb_scr_mode.addItem('整个显示器', 'full')
        self.cmb_scr_mode.addItem('多块区域（推荐）', 'regions')
        self.cmb_scr_mode.addItem('指定窗口', 'window')
        self.cmb_scr_mode.currentIndexChanged.connect(self._on_scr_mode_changed)
        form.addRow('抓取范围', self.cmb_scr_mode)

        self.w_scr_window = QWidget()
        wr = QHBoxLayout(self.w_scr_window)
        wr.setContentsMargins(0, 0, 0, 0)
        wr.setSpacing(6)
        self.cmb_scr_window = QComboBox()
        self.cmb_scr_window.setMinimumWidth(240)
        self.cmb_scr_window.setToolTip('被别的窗口挡住也不影响抓取')
        self.cmb_scr_window.currentIndexChanged.connect(self._on_scr_window_pick)
        btn_refresh = QPushButton('刷新')
        btn_refresh.clicked.connect(lambda: self._reload_windows(keep=True))
        wr.addWidget(self.cmb_scr_window, 1)
        wr.addWidget(btn_refresh)
        form.addRow('监视窗口', self.w_scr_window)

        self.lbl_scr_region = QLabel('—')
        self.lbl_scr_region.setObjectName('hint')
        form.addRow('监视区域', self.lbl_scr_region)

        self.sp_scr_interval = QDoubleSpinBox()
        self.sp_scr_interval.setRange(0.1, 5.0)
        self.sp_scr_interval.setSingleStep(0.1)
        self.sp_scr_interval.setDecimals(1)
        self.sp_scr_interval.setSuffix(' 秒')
        form.addRow('抓取间隔', self.sp_scr_interval)
        lay.addLayout(form)

        self.ck_hide_self = QCheckBox('抓屏时本软件隐身（不挡住被监视的画面）')
        self.ck_hide_self.setToolTip(
            '开着：监测期间本软件窗口从抓屏画面里"消失"，画面露出的是它后面的'
            '真实 AGC 内容，判据不会把自己的界面当成 AGC。\n'
            '代价：这时用系统截图工具截本软件，会截不到它。\n'
            '关掉：抓到的画面就是屏幕上看到的（含本软件窗口）。\n'
            '需要 Win10 2004 及以上；老系统会自动退化成"不隐身"。')
        lay.addWidget(self.ck_hide_self)

        lay.addWidget(_hint('框区域请用主界面右侧「采集 — 添加区域…」：一次可以连续框多块，'
                            '每块直接成为一个任务，改完即时生效。'))
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------
    def _on_scr_mode_changed(self, *_args):
        mode = self.cmb_scr_mode.currentData() or 'full'
        self.w_scr_window.setVisible(mode == 'window')
        self.lbl_scr_region.setVisible(mode == 'regions')
        if mode == 'window' and self.cmb_scr_window.count() == 0:
            self._reload_windows(keep=True)
        self._update_scr_region_label()

    def _update_scr_region_label(self):
        regs = getattr(self, '_scr_regions', None) or []
        if not regs:
            self.lbl_scr_region.setText('还没有框区域（在主界面右侧「采集」里添加）')
            return
        area = sum(float(r[2]) * float(r[3]) for r in regs if len(r) == 4)
        self.lbl_scr_region.setText('%d 块，合计占屏 %.0f%%（在主界面右侧「采集」里增删）'
                                    % (len(regs), area * 100))

    def _reload_windows(self, keep=False):
        """列出当前可见窗口。keep=True 时尽量保留已选中的那一项。"""
        from ..source import winsnap
        old_hwnd = int(getattr(self, '_scr_hwnd', 0) or 0)
        old_title = getattr(self, '_scr_title', '') or ''
        self.cmb_scr_window.blockSignals(True)
        self.cmb_scr_window.clear()
        wins = winsnap.list_windows() if winsnap.IS_WINDOWS else []
        for it in wins:
            label = '%s　（%d×%d）' % (it['title'], it['w'], it['h'])
            self.cmb_scr_window.addItem(label, it)
        if not wins:
            self.cmb_scr_window.addItem('（没有可选窗口，请改用框选区域）', {})
        # 恢复之前的选择：先按句柄，再按标题
        idx = -1
        for i in range(self.cmb_scr_window.count()):
            d = self.cmb_scr_window.itemData(i) or {}
            if old_hwnd and d.get('hwnd') == old_hwnd:
                idx = i
                break
        if idx < 0 and old_title:
            for i in range(self.cmb_scr_window.count()):
                d = self.cmb_scr_window.itemData(i) or {}
                if old_title in str(d.get('title', '')):
                    idx = i
                    break
        self.cmb_scr_window.setCurrentIndex(max(0, idx))
        self.cmb_scr_window.blockSignals(False)
        if not keep or idx < 0:
            self._on_scr_window_pick(self.cmb_scr_window.currentIndex())

    def _on_scr_window_pick(self, *_args):
        d = self.cmb_scr_window.currentData() or {}
        self._scr_hwnd = int(d.get('hwnd') or 0)
        self._scr_title = str(d.get('title') or '')

    def _page_replay(self):
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(8)
        row = QHBoxLayout()
        self.ed_replay = QLineEdit()
        self.ed_replay.setPlaceholderText('选择用于回放调参的视频文件')
        btn = QPushButton('浏览…')
        btn.clicked.connect(self._pick_replay)
        row.addWidget(self.ed_replay, 1)
        row.addWidget(btn)
        form.addRow('视频文件', row)
        self.sp_speed = QDoubleSpinBox()
        self.sp_speed.setRange(1, 60)
        self.sp_speed.setDecimals(0)
        self.sp_speed.setSuffix(' 倍速')
        form.addRow('回放倍速', self.sp_speed)
        form.addRow('', _hint('回放用于离线调参与故障复现：把冻结段注入后跑批，'
                              '可直接得到检出延迟、漏报和误报三个指标。'))
        return w

    def _page_stream(self):
        w = QWidget()
        form = QFormLayout(w)
        form.setSpacing(8)
        self.ed_stream = QLineEdit()
        self.ed_stream.setPlaceholderText('rtsp://user:pass@192.168.1.64:554/Streaming/Channels/101')
        form.addRow('流地址', self.ed_stream)
        form.addRow('', _hint('支持 RTSP / HTTP / RTMP。程序强制用 TCP 传输：'
                              'UDP 丢包产生的花屏会被帧差判据误判成"画面在变"。'))
        return w

    def _page_external(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 8, 4, 8)
        lay.addWidget(_hint('外部推流：由其他程序把画面推给本应用，适合以后接微信机器人、'
                            '解码器或第三方平台。'))
        lay.addWidget(_hint('接口：\n'
                            '  from agc_watch.source.external import push_frame, push_jpeg\n'
                            '  push_frame(bgr_ndarray)   # OpenCV 图像\n'
                            '  push_jpeg(jpeg_bytes)     # 机器人/HTTP 收到的图片'))
        lay.addWidget(_hint('判据侧只取最新一帧，对方推得快也不会堆积。'
                            '若对方在卡死时仍持续推同一张旧图，冻结判据照样能识别。'))
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------
    def _page_judge(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)

        form = QFormLayout()
        form.setSpacing(8)
        self.sp_ts = QSpinBox()
        self.sp_ts.setRange(2, 600)
        self.sp_ts.setSuffix(' 秒')
        self.sp_ts.valueChanged.connect(self._update_delay_hint)
        form.addRow('采样周期 T_s', self.sp_ts)

        self.sp_d = QSpinBox()
        self.sp_d.setRange(30, 600)
        self.sp_d.setSingleStep(10)
        self.sp_d.setSuffix(' 秒')
        self.sp_d.valueChanged.connect(self._update_delay_hint)
        form.addRow('默认判定时长 D', self.sp_d)

        # 这两项只影响"多久看一次"，不影响报警本身：
        # 到点时该报还是立刻报，只是检查的频次降低了。
        self.sp_state_every = QSpinBox()
        self.sp_state_every.setRange(0, 300)
        self.sp_state_every.setSingleStep(5)
        self.sp_state_every.setSpecialValueText('跟随采样周期')
        self.sp_state_every.setSuffix(' 秒')
        self.sp_state_every.setToolTip('状态（压板）判据多久检查一次。0 = 每个采样周期都查。')
        form.addRow('状态判据间隔', self.sp_state_every)

        self.sp_text_every = QSpinBox()
        self.sp_text_every.setRange(0, 600)
        self.sp_text_every.setSingleStep(10)
        self.sp_text_every.setSpecialValueText('跟随采样周期')
        self.sp_text_every.setSuffix(' 秒')
        self.sp_text_every.setToolTip('文字判据多久跑一次（OCR 单次 60~330 毫秒，降频可省 CPU）。'
                                      '0 = 每个采样周期都跑。')
        form.addRow('文字判据间隔', self.sp_text_every)

        self.sp_stamp_every = QSpinBox()
        self.sp_stamp_every.setRange(0, 600)
        self.sp_stamp_every.setSingleStep(5)
        self.sp_stamp_every.setSpecialValueText('跟随采样周期')
        self.sp_stamp_every.setSuffix(' 秒')
        self.sp_stamp_every.setToolTip('指令时间判据多久跑一次（要 OCR，比帧差慢）。'
                                       '0 = 每个采样周期都跑。')
        form.addRow('指令判据间隔', self.sp_stamp_every)

        self.sp_tpix = QSpinBox()
        self.sp_tpix.setRange(4, 60)
        form.addRow('像素差阈值 T_pix', self.sp_tpix)

        self.sp_rmove = QDoubleSpinBox()
        self.sp_rmove.setRange(0.1, 20.0)
        self.sp_rmove.setSingleStep(0.1)
        self.sp_rmove.setSuffix(' %')
        form.addRow('变化像素占比 R_move', self.sp_rmove)

        self.sp_tluma = QSpinBox()
        self.sp_tluma.setRange(5, 80)
        form.addRow('亮度突变阈值 T_luma', self.sp_tluma)

        self.sp_tstd = QDoubleSpinBox()
        self.sp_tstd.setRange(0.5, 30.0)
        self.sp_tstd.setSingleStep(0.5)
        self.sp_tstd.setDecimals(1)
        form.addRow('遮挡判定方差 T_std', self.sp_tstd)

        self.sp_stack = QSpinBox()
        self.sp_stack.setRange(0, 15)
        self.sp_stack.setSpecialValueText('关闭')
        self.sp_stack.setSuffix(' 帧')
        self.sp_stack.setToolTip(
            '状态 / 文字 / 指令时间三类判据，在识别前先把最近几帧按同一块区域'
            '逐像素取中位数，再交给判据。\n'
            '作用：压掉视频压缩带来的块噪声，深色底上的小红字边缘更干净。\n'
            '不是提高分辨率——源画面只有 960×544 的话，放大也造不出细节。\n'
            '0 = 关闭（只看当前帧）；推荐 5。卡死判据不用叠加，它要的就是帧间真实差异。')
        form.addRow('多帧叠加', self.sp_stack)
        lay.addLayout(form)

        self.lbl_delay = _hint('')
        lay.addWidget(self.lbl_delay)
        lay.addWidget(_hint('判定时长只对"数据卡死"生效，可在每个任务的配置里单独调。'))
        lay.addWidget(_hint('压板这类状态是保持型的，30 秒看一次就够；卡死必须跟着采样周期'
                            '密集看帧差，所以两者分开设。'))
        lay.addWidget(_hint('指令时间判据要跑 OCR（单次约 250~330 毫秒），一分钟才变一次时'
                            '把间隔设成 30~60 秒能省不少 CPU。'))
        lay.addWidget(_hint('多帧叠加：把最近几帧按 ROI 取中位数，压掉视频块噪声，'
                            '深底小字更干净。它提高采样质量，不是分辨率。'))
        lay.addStretch(1)
        return w

    def _page_notify(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)

        self.ck_popup = QCheckBox('异常时弹窗提醒')
        self.ck_sound = QCheckBox('异常时发出提示音')
        self.ck_tray = QCheckBox('托盘图标变色并弹出气泡')
        lay.addWidget(self.ck_popup)
        lay.addWidget(self.ck_sound)
        lay.addWidget(self.ck_tray)
        lay.addWidget(_hint('弹窗不挂在主窗口下，缩到托盘时照样弹得出来。'))

        form = QFormLayout()
        form.setSpacing(8)
        self.ed_hook = QLineEdit()
        self.ed_hook.setPlaceholderText('群机器人 Webhook 地址，留空则不发外部通知')
        form.addRow('Webhook', self.ed_hook)

        self.cmb_hook_kind = QComboBox()
        self.cmb_hook_kind.addItem('企业微信群机器人', 'wecom')
        self.cmb_hook_kind.addItem('钉钉群机器人', 'dingtalk')
        self.cmb_hook_kind.addItem('自定义接口（POST JSON）', 'generic')
        form.addRow('接口类型', self.cmb_hook_kind)

        self.sp_cooldown = QSpinBox()
        self.sp_cooldown.setRange(10, 3600)
        self.sp_cooldown.setSingleStep(30)
        self.sp_cooldown.setSuffix(' 秒')
        self.sp_cooldown.setToolTip('异常出现的那一刻立刻报警（不受这个值影响）。\n'
                                    '之后这条异常还在持续时，隔这么久再弹一次窗、'
                                    '再记一条日志。\n'
                                    '调大 = 少打扰；调小 = 一直提醒到人去处理。')
        form.addRow('下一次报警间隔', self.sp_cooldown)
        lay.addLayout(form)

        self.ck_repopup = QCheckBox(
            '同一异常未确认时，按间隔再弹一次窗（覆盖上一窗口，并提示未确认条数）')
        self.ck_repopup.setToolTip('关掉后：只在第一次异常时弹窗，持续期间只更新顶部横幅、'
                                   '托盘变红和日志，不再打扰。\n'
                                   '勾上后：按上面的间隔重复弹窗，弹窗只有一个，'
                                   '新内容覆盖旧内容，不会叠一堆窗口。')
        lay.addWidget(self.ck_repopup)

        row = QHBoxLayout()
        btn_test = QPushButton('发送测试消息')
        btn_test.clicked.connect(self._test_webhook)
        row.addWidget(btn_test)
        self.lbl_hook_state = _hint('')
        row.addWidget(self.lbl_hook_state, 1)
        lay.addLayout(row)
        lay.addWidget(_hint('企业微信/钉钉群机器人的地址在群设置里添加机器人后获得。'
                            '发送走独立线程、不走本机代理，网络不通不会卡住监测。'))
        lay.addStretch(1)
        return w

    def _page_system(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)

        self.ck_boot = QCheckBox('开机自动启动（登录后常驻托盘）')
        lay.addWidget(self.ck_boot)

        form = QFormLayout()
        form.setSpacing(8)
        row = QHBoxLayout()
        self.ed_events = QLineEdit()
        btn = QPushButton('浏览…')
        btn.clicked.connect(self._pick_events)
        row.addWidget(self.ed_events, 1)
        row.addWidget(btn)
        form.addRow('截图目录', row)

        row_log = QHBoxLayout()
        self.ed_logs = QLineEdit()
        btn_log = QPushButton('浏览…')
        btn_log.clicked.connect(self._pick_logs)
        row_log.addWidget(self.ed_logs, 1)
        row_log.addWidget(btn_log)
        form.addRow('日志目录', row_log)

        self.sp_keep = QSpinBox()
        self.sp_keep.setRange(1, 365)
        self.sp_keep.setSuffix(' 天')
        self.sp_keep.setToolTip('超过这个天数的日志文件与报警截图会自动删除')
        form.addRow('日志保留', self.sp_keep)
        lay.addLayout(form)

        self.ck_shot = QCheckBox('报警时保存现场截图（双击日志行可打开）')
        lay.addWidget(self.ck_shot)

        lay.addWidget(_hint('日志一天一个文件（AGC-2026-12-10.log），tab 分隔，'
                            '可用 Excel 或记事本直接打开。超过保留天数的旧文件、'
                            '以及本程序生成的超期报警截图会在每天写入时自动清理。'))
        lay.addWidget(_hint('配置文件：%s' % (self.cfg_path or 'agc_config.json')))
        lay.addWidget(_hint('配置文件是纯 JSON，改坏了可直接删掉，程序会用默认值重建。'))
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------
    def _on_src_changed(self, idx):
        kind = self.cmb_src.itemData(idx)
        order = [k for k, _ in SOURCE_TYPES]
        if kind in order:
            self.stack.setCurrentIndex(order.index(kind))
            self.stack.setVisible(kind != 'external')

    def _pick_replay(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择回放视频', '',
                                              '视频文件 (*.mp4 *.avi *.mkv *.mov)')
        if path:
            self.ed_replay.setText(path)

    def _pick_events(self):
        path = QFileDialog.getExistingDirectory(self, '选择截图目录',
                                                self.ed_events.text() or '')
        if path:
            self.ed_events.setText(path)

    def _pick_logs(self):
        path = QFileDialog.getExistingDirectory(self, '选择日志目录',
                                                self.ed_logs.text() or '')
        if path:
            self.ed_logs.setText(path)

    def _update_delay_hint(self):
        ts = self.sp_ts.value()
        d = self.sp_d.value()
        note = (getattr(self, 'cfg', {}) or {}).get('timing', {}).get('T_s_note', '')
        self.lbl_delay.setText(
            '卡死报警时间 = 画面静止开始 + D = %d 秒（D=%d）。采样每 %d 秒看一次，'
            '只决定多久发现，日志首报时间已回溯到真实达到时刻，不再加一个采样周期。%s'
            % (d, d, ts, ('　⚠ ' + note) if note else ''))

    def _test_webhook(self):
        url = self.ed_hook.text().strip()
        if not url:
            QMessageBox.information(self, '未填写地址', '请先填入群机器人 Webhook 地址。')
            return
        from ..alarm.notify import WebhookChannel
        ch = WebhookChannel(url, self.cmb_hook_kind.currentData())
        ok = ch.send({'level': '测试', 'time': time.strftime('%H:%M:%S'),
                      'task': '设置对话框', 'kind': 'test',
                      'text': '这是一条来自 AGC 盯屏守护的测试消息'})
        self.lbl_hook_state.setText('已提交发送，请到群里确认是否收到'
                                    if ok else '发送失败：地址为空')

    # ------------------------------------------------------------------
    def _load(self):
        cfg = self.cfg
        src = cfg.get('source', {})
        idx = self.cmb_src.findData(src.get('type', 'usb'))
        self.cmb_src.setCurrentIndex(max(0, idx))
        self._on_src_changed(self.cmb_src.currentIndex())

        u = src.get('usb') or {}
        self.sp_usb_index.setValue(int(u.get('index', 0)))
        res = (int(u.get('width', 1920)), int(u.get('height', 1080)))
        ridx = self.cmb_usb_res.findData(res)
        self.cmb_usb_res.setCurrentIndex(ridx if ridx >= 0 else 1)
        self.sp_usb_fps.setValue(int(u.get('fps', 10)))

        sc = src.get('screen') or {}
        self.sp_scr_index.setValue(int(sc.get('index', 0)))
        self.sp_scr_interval.setValue(float(sc.get('interval', 0.2)))
        midx = self.cmb_scr_mode.findData(sc.get('mode', 'full') or 'full')
        self.cmb_scr_mode.setCurrentIndex(max(0, midx))
        self._scr_regions = [list((r or {}).get('rect') or [])
                             for r in (sc.get('regions') or [])]
        self._scr_hwnd = int(sc.get('hwnd', 0) or 0)
        self._scr_title = sc.get('title', '') or ''
        self.ck_hide_self.setChecked(bool(sc.get('hide_self', True)))
        self._on_scr_mode_changed()
        if self.cmb_scr_mode.currentData() == 'window':
            self._reload_windows(keep=True)

        rp = src.get('replay') or {}
        self.ed_replay.setText(rp.get('path', ''))
        self.ed_replay.setCursorPosition(0)
        self.sp_speed.setValue(float(rp.get('speed', 6)))

        self.ed_stream.setText((src.get('stream') or {}).get('url', ''))

        t = cfg.get('timing', {})
        self.sp_ts.setValue(int(t.get('T_s', 5)))
        self.sp_d.setValue(int(t.get('D_default', 120)))
        self.sp_state_every.setValue(int(t.get('state_every', 0) or 0))
        self.sp_text_every.setValue(int(t.get('text_every', 0) or 0))
        self.sp_stamp_every.setValue(int(t.get('stamp_every', 0) or 0))
        self._update_delay_hint()

        j = cfg.get('judge', {})
        self.sp_tpix.setValue(int(j.get('T_pix', 12)))
        self.sp_rmove.setValue(float(j.get('R_move', 0.015)) * 100.0)
        self.sp_tluma.setValue(int(j.get('T_luma', 18)))
        self.sp_tstd.setValue(float(j.get('T_std', 3)))
        self.sp_stack.setValue(int(j.get('stack_frames', 5) or 0))

        n = cfg.get('notify', {})
        self.ck_popup.setChecked(bool(n.get('popup', True)))
        self.ck_sound.setChecked(bool(n.get('sound', True)))
        self.ck_tray.setChecked(bool(n.get('tray', True)))
        self.ed_hook.setText(n.get('webhook', ''))
        hidx = self.cmb_hook_kind.findData(n.get('webhook_kind', 'wecom'))
        self.cmb_hook_kind.setCurrentIndex(hidx if hidx >= 0 else 0)
        self.sp_cooldown.setValue(int(n.get('cooldown', 300)))
        self.ck_repopup.setChecked(bool(n.get('repopup', True)))

        st = cfg.get('store', {})
        self.ed_events.setText(st.get('dir', 'events'))
        self.ed_events.setCursorPosition(0)
        self.ed_logs.setText(st.get('log_dir', 'logs'))
        self.ed_logs.setCursorPosition(0)
        self.sp_keep.setValue(int(st.get('keep_days', 30)))
        self.ck_shot.setChecked(bool(st.get('save_snapshot', True)))
        self.ck_boot.setChecked(self.autostart)

    def _collect(self):
        cfg = self.cfg
        src = cfg.setdefault('source', {})
        kind = self.cmb_src.currentData()
        src['type'] = kind
        u = src.setdefault('usb', {})
        u['index'] = self.sp_usb_index.value()
        res = self.cmb_usb_res.currentData()
        if res:
            u['width'], u['height'] = int(res[0]), int(res[1])
        u['fps'] = self.sp_usb_fps.value()

        sc = src.setdefault('screen', {})
        sc['index'] = self.sp_scr_index.value()
        sc['interval'] = float(self.sp_scr_interval.value())
        sc['mode'] = self.cmb_scr_mode.currentData() or 'full'
        sc['hwnd'] = int(getattr(self, '_scr_hwnd', 0) or 0)
        sc['title'] = getattr(self, '_scr_title', '') or ''
        sc['hide_self'] = self.ck_hide_self.isChecked()
        # regions 不在这里改：它属于"主界面右侧「采集」"的范畴，self.cfg 是深拷贝，
        # 原样带回去即可（migrate 会补齐 id / rect 格式）。

        rp = src.setdefault('replay', {})
        rp['path'] = self.ed_replay.text().strip()
        rp['speed'] = float(self.sp_speed.value())

        src.setdefault('stream', {})['url'] = self.ed_stream.text().strip()

        t = cfg.setdefault('timing', {})
        t['T_s'] = self.sp_ts.value()
        t['D_default'] = self.sp_d.value()
        t['state_every'] = self.sp_state_every.value()
        t['text_every'] = self.sp_text_every.value()
        t['stamp_every'] = self.sp_stamp_every.value()

        j = cfg.setdefault('judge', {})
        j['T_pix'] = self.sp_tpix.value()
        j['R_move'] = round(self.sp_rmove.value() / 100.0, 4)
        j['T_luma'] = self.sp_tluma.value()
        j['T_std'] = round(self.sp_tstd.value(), 2)
        j['stack_frames'] = int(self.sp_stack.value())

        n = cfg.setdefault('notify', {})
        n['popup'] = self.ck_popup.isChecked()
        n['sound'] = self.ck_sound.isChecked()
        n['tray'] = self.ck_tray.isChecked()
        n['webhook'] = self.ed_hook.text().strip()
        n['webhook_kind'] = self.cmb_hook_kind.currentData()
        n['cooldown'] = self.sp_cooldown.value()
        n['repopup'] = self.ck_repopup.isChecked()

        st = cfg.setdefault('store', {})
        st['dir'] = self.ed_events.text().strip() or 'events'
        st['log_dir'] = self.ed_logs.text().strip() or 'logs'
        st['keep_days'] = int(self.sp_keep.value())
        st['save_snapshot'] = self.ck_shot.isChecked()

        self.autostart = self.ck_boot.isChecked()
        return cfg

    def accept(self):
        self._collect()
        super(SettingsDialog, self).accept()

    def result_cfg(self):
        return self._collect()
