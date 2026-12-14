# -*- coding: utf-8 -*-
"""全局设置弹窗：采集来源、判据参数、通知通道、系统选项。

早前这些参数直接摊在主界面上，占地方且容易误改。现在收进一个弹窗，
主界面只留"任务 + 状态 + 日志"，和参考界面的"全局设置"一致。
"""

import copy
import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QDoubleSpinBox, QFileDialog,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QSpinBox,
                               QStackedWidget, QTabWidget, QVBoxLayout,
                               QWidget)

from ..alarm.notify import check_url, looks_ntfy, normalize_url, ntfy_topic
from ..config import MIN_COOLDOWN, save_config
from ..source import SOURCE_TYPES
from ..source.stream import VENDOR_TEMPLATES, probe_stream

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
        # 页内「保存」过没有：关闭窗口时主窗口据此决定要不要重读配置
        self._saved_inline = False
        # 网络流"测试连接"用：线程里探，主线程轮询拿结果（不阻塞模态弹窗）
        self._stream_result = None
        self._stream_timer = QTimer(self)
        self._stream_timer.setInterval(120)
        self._stream_timer.timeout.connect(self._poll_stream_test)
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
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_vendor = QComboBox()
        for name, tpl, tip in VENDOR_TEMPLATES:
            self.cmb_vendor.addItem(name, tpl)
        self.cmb_vendor.setToolTip('选厂商会带入常用地址模板，再把 user/pass/IP 换成实际值')
        form.addRow('厂商模板', self.cmb_vendor)
        self.ed_stream = QLineEdit()
        self.ed_stream.setPlaceholderText('rtsp://user:pass@192.168.1.64:554/Streaming/Channels/101')
        form.addRow('流地址', self.ed_stream)
        # 在 ed_stream 建好后再连接，避免 addItem 时首次触发覆盖
        self.cmb_vendor.currentIndexChanged.connect(self._on_vendor_template)
        self.lbl_vendor_tip = _hint('')
        form.addRow('', self.lbl_vendor_tip)
        lay.addLayout(form)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.lbl_stream_state = _hint('')
        btn_save_stream = QPushButton('保存')
        btn_save_stream.setToolTip('把流地址立刻写进配置文件，测完可直接关窗')
        btn_save_stream.clicked.connect(lambda: self._save_inline(self.lbl_stream_state))
        self.btn_test_stream = QPushButton('测试连接')
        self.btn_test_stream.setToolTip('先保存，再按这个地址取几帧，验证能不能连上、分辨率与耗时')
        self.btn_test_stream.clicked.connect(self._test_stream)
        row.addWidget(btn_save_stream)
        row.addWidget(self.btn_test_stream)
        row.addWidget(self.lbl_stream_state, 1)
        lay.addLayout(row)

        lay.addWidget(_hint('支持 RTSP / HTTP / RTMP。程序强制用 TCP 传输：'
                            'UDP 丢包产生的花屏会被帧差判据误判成"画面在变"。'))
        lay.addWidget(_hint('接上以后用法和 USB 完全一样：画面区出现实时画面 → 「框选新任务」'
                            '框出要盯的那块 → 判据、报警截图、日志全都照常，'
                            'ROI 仍是 0~1 相对坐标，换分辨率不会失效。'))
        lay.addStretch(1)
        return w

    def _on_vendor_template(self, idx):
        """选厂商时带入地址模板与提示；不动用户已经手填的地址。"""
        tpl = self.cmb_vendor.itemData(idx) or ''
        tip = VENDOR_TEMPLATES[idx][2] if 0 <= idx < len(VENDOR_TEMPLATES) else ''
        self.lbl_vendor_tip.setText(tip)
        if not tpl:
            return
        current = self.ed_stream.text().strip()
        # 空、或还是上一个厂商的模板（含占位 user:pass）才覆盖
        if not current or 'user:pass@' in current:
            self.ed_stream.setText(tpl)

    def _test_stream(self):
        """在后台按当前地址取几帧，回报"能不能用、多大、多快"。

        为什么要有这个按钮：RTSP 在现场是最容易卡在"地址对/不对"和"账号密码"上的，
        没有它就只能配完保存 → 开始监测 → 看画面区是不是黑的，来回折腾。
        """
        url = self.ed_stream.text().strip()
        if not url:
            self.lbl_stream_state.setText('先填流地址')
            return
        # 先落盘：测通了这套地址就是可用的，直接关窗不该丢
        self._save_inline()
        self.btn_test_stream.setEnabled(False)
        self.lbl_stream_state.setText('正在连接…（最长 8 秒，可继续改别的设置）')
        self._stream_result = None

        def work(u=url):
            self._stream_result = self._probe_stream(u)

        t = threading.Thread(target=work, name='stream-test')
        t.daemon = True
        t.start()
        self._stream_timer.start()

    def _poll_stream_test(self):
        r = self._stream_result
        if r is None:
            return
        self._stream_timer.stop()
        if not self.isVisible():
            return
        self.btn_test_stream.setEnabled(True)
        if r.get('ok'):
            self.lbl_stream_state.setText(
                '连上了：%d×%d，抓到 %d 帧，用时 %.1f 秒%s'
                % (r['w'], r['h'], r['n'], r['cost'],
                   ('，源帧率 %.0f' % r['fps']) if r.get('fps') else ''))
            self.lbl_stream_state.setStyleSheet('color:#1B6E3C;')
        else:
            self.lbl_stream_state.setText('连不上：%s' % r.get('err'))
            self.lbl_stream_state.setStyleSheet('color:#B3261E;')

    @staticmethod
    def _probe_stream(url):
        """取几帧就走。与实际上采集共用 stream.probe_stream，保证所见即所得。"""
        return probe_stream(url)

    def _page_external(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(4, 8, 4, 8)
        lay.setSpacing(6)
        lay.addWidget(_hint('这个模式没有"可直接播放的画面"：本机不主动去取流，'
                            '由别的程序把画面推给本应用。所以选了它、又没程序在推，'
                            '画面区就会一直空着——这是正常的，不是坏了。'))
        lay.addWidget(_hint('适用场景：以后要接微信机器人、解码器、第三方平台，'
                            '或自己写个小脚本把某路画面转发进来。'
                            '现在的现场（USB 相机拍 AGC 屏）用不到它，直接用「USB 摄像头」。'))
        lay.addWidget(_hint('接口（在推画面那一侧的程序里调用，不是在本应用界面里填）：\n'
                            '  from agc_watch.source.external import push_frame, push_jpeg\n'
                            '  push_frame(bgr_ndarray)   # OpenCV 图像\n'
                            '  push_jpeg(jpeg_bytes)     # 机器人/HTTP 收到的图片'))
        lay.addWidget(_hint('判据侧只取最新一帧，推得快也不会堆积；'
                            '对方卡死时仍持续推同一张旧图，卡死判据照样能识别。'))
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

        # V8：采样周期 T_s 与判定时长 D 已经搬到"每个任务"里（任务配置弹窗的
        # 基本页 / 各判据页）。这里再放一份只会互相打架——原来那份"默认 D"
        # 只是新任务的初值，老任务写进配置后就不读了，改了看着没反应，
        # 现场的原话就是"D 改不了，改完又变回 121"。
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
            '状态 / 文字两类判据，在识别前先把最近几帧按同一块区域'
            '逐像素取中位数，再交给判据。\n'
            '作用：压掉视频压缩带来的块噪声，深色底上的小红字边缘更干净。\n'
            '不是提高分辨率——源画面只有 960×544 的话，放大也造不出细节。\n'
            '0 = 关闭（只看当前帧）；推荐 5。卡死判据不用叠加，它要的就是帧间真实差异。')
        form.addRow('多帧叠加', self.sp_stack)
        lay.addLayout(form)

        # 采样时间与判定时长都在任务里，这一页只剩"怎么看像素"的阈值。
        lay.addWidget(_hint('采样时间 T_s 与各判据的判断时长 D 不在这一页：'
                            '打开任意任务的配置弹窗，基本页设采样时间，'
                            '卡死 / 状态页各设自己的判断时长。'))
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
        self.ed_hook.setPlaceholderText(
            '群机器人地址，或 ntfy 的 https://ntfy.sh/随机topic；留空则不发外部通知')
        # 主题名单独给一个复制按钮：手机端订阅要"一字不差"，手敲 test→text
        # 这种错误软件这边完全正常、手机上永远收不到，也查不出来。
        self.btn_copy_topic = QPushButton('复制主题名')
        self.btn_copy_topic.setToolTip(
            '把 ntfy 主题名（如 agc-test-8k3m9p2x）复制到剪贴板。\n'
            '手机上 ntfy App 里"订阅主题"时粘贴进去，不要手敲：\n'
            '少一个字母、test 打成 text，服务器两端都正常，手机就是收不到。')
        self.btn_copy_topic.clicked.connect(self._copy_topic)
        row_hook = QHBoxLayout()
        row_hook.setContentsMargins(0, 0, 0, 0)
        row_hook.setSpacing(6)
        row_hook.addWidget(self.ed_hook, 1)
        row_hook.addWidget(self.btn_copy_topic)
        form.addRow('Webhook', row_hook)

        self.cmb_hook_kind = QComboBox()
        self.cmb_hook_kind.addItem('企业微信群机器人', 'wecom')
        self.cmb_hook_kind.addItem('钉钉群机器人', 'dingtalk')
        self.cmb_hook_kind.addItem('ntfy 手机推送（免费）', 'ntfy')
        self.cmb_hook_kind.addItem('自定义接口（POST JSON）', 'generic')
        self.cmb_hook_kind.currentIndexChanged.connect(self._on_hook_kind)
        form.addRow('接口类型', self.cmb_hook_kind)

        self.ed_ntfy_token = QLineEdit()
        self.ed_ntfy_token.setPlaceholderText(
            '仅自建 ntfy 私服需要；公共实例 ntfy.sh 留空即可')
        form.addRow('ntfy 令牌', self.ed_ntfy_token)

        self.sp_cooldown = QSpinBox()
        # 下限 1 分钟：10 秒重弹会让值班觉得"弹窗关不掉"，也确实是同一件事
        # 反复打断人。异常出现的那一刻照旧立刻报警，不受这个值影响。
        self.sp_cooldown.setRange(MIN_COOLDOWN, 3600)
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

        # 手机通知和报警间隔的关系：默认"只发首报"。
        # 弹窗可以反复提醒（人就在电脑前），手机是响铃——5 分钟一次会被直接静音，
        # 真出事那次反而漏掉。要"和报警间隔一致"就勾这里。
        self.ck_repeat_push = QCheckBox(
            '手机/群通知也跟着上面的间隔重复发（持续中的告警）')
        self.ck_repeat_push.setToolTip(
            '不勾（默认）：一次异常只发一条手机通知，持续中只在电脑上重复弹窗。\n'
            '勾上：跟「下一次报警间隔」完全一致，每到一个间隔再发一条。\n'
            '第一次报警永远是立刻发的，不受这个选项和间隔影响。')
        lay.addWidget(self.ck_repeat_push)

        row = QHBoxLayout()
        self.lbl_hook_state = _hint('')
        btn_save = QPushButton('保存')
        btn_save.setToolTip('把这一页填的地址/令牌立刻写进配置文件。\n'
                            '点完可以直接关窗口，不用再点底部的「保存」。')
        btn_save.clicked.connect(lambda: self._save_inline(self.lbl_hook_state))
        btn_test = QPushButton('发送测试消息')
        btn_test.setToolTip('先保存，再发一条测试消息到上面的地址')
        btn_test.clicked.connect(self._test_webhook)
        row.addWidget(btn_save)
        row.addWidget(btn_test)
        row.addWidget(self.lbl_hook_state, 1)
        lay.addLayout(row)
        lay.addWidget(_hint('点「保存」或「发送测试消息」都会把这一页立刻写进配置文件，'
                            '填错了不用重来，也不用再点底部的保存。\n'
                            '企业微信/钉钉地址在群设置里添加机器人后获得；ntfy 用 '
                            'https://ntfy.sh/随机topic（手机装 ntfy App 订阅同一个 topic）。'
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
            # 早前这里是 setVisible(kind != 'external')：外部推流"没有可配置项"，
            # 于是把整块内容区藏了——连那页的说明一起藏掉，用户看到的是一片空白，
            # 只能猜"这个模式怎么没内容"。说明恰恰是这页唯一的用处，必须显示。
            self.stack.setVisible(True)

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

    # ------------------------------------------------------------------
    def saved_inline(self):
        """窗口内点过「保存」没有：主窗口据此在关窗后重读配置。"""
        return self._saved_inline

    def _hook_state(self, text, bad=False):
        """通知页那行状态：正常是灰字，出问题变红——不看着点根本注意不到。"""
        self.lbl_hook_state.setText(text)
        self.lbl_hook_state.setStyleSheet(
            'color:#B3261E;' if bad else '')

    def _save_inline(self, label=None):
        """把当前填写内容立刻写进配置文件，**不关闭窗口**。

        专门给"填地址 → 点测试 → 顺手关窗"这种用法兜底：以前只有底部「保存」
        会落盘，测完直接关窗（或点取消）刚填的地址就丢了，下次还得重敲。

        地址填错（少协议、类型和地址对不上）时**不落盘**并当场说明原因：
        以前这类值会安静地存进去，然后每次告警都发不出去，界面上一点提示都没有。
        """
        cfg = self._collect()          # 先把地址规整、类型对齐，再校验
        n = cfg.get('notify') or {}
        ok, why = check_url(n.get('webhook', ''), n.get('webhook_kind', ''))
        if not ok:
            self._saved_inline = False
            if label is not None:
                self._hook_state('地址不能用：%s' % why, bad=True)
            return False
        path = self.cfg_path or 'agc_config.json'
        try:
            save_config(cfg, path)
        except (ValueError, OSError) as exc:
            self._saved_inline = False
            if label is not None:
                self._hook_state('保存失败：%s'
                                 % str(exc).replace('\n', ' ')[:90], bad=True)
            return False
        self._saved_inline = True
        if label is not None:
            self._hook_state('已保存到配置文件（%s），可以直接关窗'
                             % time.strftime('%H:%M:%S'))
        return True

    def _copy_topic(self):
        """复制 ntfy 主题名。手机上要订阅的就是这一串，粘贴别手敲。"""
        topic = ntfy_topic(self.ed_hook.text())
        if not topic:
            self._hook_state('地址里还没有 topic —— 应该是 https://ntfy.sh/主题名',
                             bad=True)
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(topic)
        self._hook_state('已复制主题名「%s」—— 手机 ntfy App 里订阅时粘贴这一串，'
                         '一个字母都不能差' % topic)

    def _on_hook_kind(self):
        """令牌框只在 ntfy 通道显示，其余通道不打扰。"""
        is_ntfy = self.cmb_hook_kind.currentData() == 'ntfy'
        self.ed_ntfy_token.setVisible(is_ntfy)
        self.btn_copy_topic.setVisible(is_ntfy)
        # QFormLayout 里隐藏控件会自动收起对应 label 行，不用手动处理

    def _test_webhook(self):
        if not self.ed_hook.text().strip():
            QMessageBox.information(self, '未填写地址', '请先填入 Webhook 地址。')
            return
        # 先落盘再发：测通了就说明这套配置能用，直接关窗也不会丢
        saved = self._save_inline()
        cfg = self._collect()
        n = cfg.get('notify') or {}
        ok, why = check_url(n.get('webhook', ''), n.get('webhook_kind', ''))
        if not ok:
            self._hook_state('地址不能用：%s' % why, bad=True)
            return
        from ..alarm.notify import WebhookChannel
        kind = n.get('webhook_kind', 'wecom')
        ch = WebhookChannel(n.get('webhook', ''), kind,
                            token=n.get('ntfy_token', ''))
        started = ch.send({'level': '测试', 'time': time.strftime('%H:%M:%S'),
                           'task': '设置对话框', 'kind': 'test',
                           'text': '这是一条来自 AGC 盯屏守护的测试消息'})
        if not started:
            self._hook_state('发送失败：地址为空', bad=True)
            return
        # 发送在独立线程里，等一拍再回填真实结果：以前只说"已提交"，
        # 地址错了也照样这么写，等于把失败藏起来了。
        self._test_ch = ch
        self._test_saved = saved
        self._hook_state('已提交，等服务器回应…')
        QTimer.singleShot(1800, self._test_webhook_result)

    def _test_webhook_result(self):
        ch = getattr(self, '_test_ch', None)
        if ch is None:
            return
        saved = bool(getattr(self, '_test_saved', False))
        if ch.sent:
            if ch.kind == 'ntfy':
                topic = ntfy_topic(ch.url)
                # 服务器收下了就说明"发"这一段全通了，剩下的只能是手机订阅名
                tip = ('已送达服务器 · 主题「%s」—— 手机没响就去 App 里核对订阅的主题名'
                       '是否一字不差（test 打成 text 这种最常见），'
                       '或用左边的「复制主题名」粘过去重新订阅' % topic)
            else:
                tip = '已发送成功 · 到群里确认是否收到'
            if saved:
                self._hook_state('已保存并发送 · ' + tip)
            else:
                self._hook_state('已发送成功，但保存失败，关窗后会丢 · ' + tip, bad=True)
        elif ch.last_error:
            self._hook_state('发送失败：%s' % ch.last_error, bad=True)
        else:
            self._hook_state('已提交，服务器还没回音（网络慢或被拦）。'
                             '到手机/群里再确认一次；地址和类型没问题就再点一次测试')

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
        self.ed_ntfy_token.setText(n.get('ntfy_token', ''))
        hidx = self.cmb_hook_kind.findData(n.get('webhook_kind', 'wecom'))
        self.cmb_hook_kind.setCurrentIndex(hidx if hidx >= 0 else 0)
        self._on_hook_kind()  # 加载后同步令牌框显隐
        self.sp_cooldown.setValue(int(n.get('cooldown', 300)))
        self.ck_repopup.setChecked(bool(n.get('repopup', True)))
        self.ck_repeat_push.setChecked(bool(n.get('repeat_push', False)))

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

        # timing 段不再由界面维护：T_s / D 都在任务上，这里只保留 config 里
        # 那几项"跟随采样周期"的默认值（0），别在这里写回任何时间参数，
        # 否则会把任务级的设置覆盖掉。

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
        url = normalize_url(self.ed_hook.text())
        kind = self.cmb_hook_kind.currentData()
        # 地址是 ntfy 主题、类型还留着"企业微信"——这是手机上收不到通知最常见
        # 的原因（发出去的是企微报文，ntfy 返回 400）。以地址为准当场改回来，
        # 并把修正后的地址写回输入框，让人看得见。
        if url and looks_ntfy(url) and kind != 'ntfy':
            kind = 'ntfy'
            idx = self.cmb_hook_kind.findData('ntfy')
            if idx >= 0:
                self.cmb_hook_kind.setCurrentIndex(idx)
        if self.ed_hook.text() != url:
            self.ed_hook.setText(url)
            self.ed_hook.setCursorPosition(0)
        n['webhook'] = url
        n['webhook_kind'] = kind
        n['ntfy_token'] = self.ed_ntfy_token.text().strip()
        n['cooldown'] = self.sp_cooldown.value()
        n['repopup'] = self.ck_repopup.isChecked()
        n['repeat_push'] = self.ck_repeat_push.isChecked()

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
