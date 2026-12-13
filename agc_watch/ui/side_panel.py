# -*- coding: utf-8 -*-
"""画面右侧的"设置"侧栏：只显示当前模式用得上的东西。

为什么要这么拆
--------------
以前所有设置都在"全局设置"弹窗里，主界面只有一排按钮。结果是两头都不顺手：

* 常用动作（换采集方式、加一块监视区域、调抓取间隔）藏进弹窗，改一次要
  "打开弹窗 → 找页签 → 改 → 保存"，而且在弹窗前看不到改完的效果；
* 弹窗里同时摆着五种来源的参数，四种与当前模式无关。

现在按"当前在看什么"来分：

    公共（工具栏 / 底部）：开始监测、停止、全部启用、全局设置、报警截图、
                          告警日志、判定播报——无论什么模式都要用；
    模式专属（本侧栏）：采集方式与区域、播放/倍速、框选新任务、整幅/分块视图
                        ——选了什么模式，才出现什么设置。

侧栏整体可以收起来（工具栏"侧栏"或右上角 »）：盯屏时把宽度全给画面。
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDoubleSpinBox, QFrame,
                               QHBoxLayout, QLabel, QPushButton, QScrollArea,
                               QSizePolicy, QSlider, QVBoxLayout, QWidget)

from ..source import SOURCE_TYPES

SOURCE_LABELS = dict(SOURCE_TYPES)


def _sec_title(text):
    lab = QLabel(text)
    lab.setObjectName('sectionTitle')
    return lab


def _hint(text):
    lab = QLabel(text)
    lab.setObjectName('hint')
    lab.setWordWrap(True)
    return lab


class SidePanel(QWidget):
    pickRegions = Signal()          # 追加/重新框选多块区域
    removeRegion = Signal(str)      # region id
    clearRegions = Signal()
    regionTasks = Signal()          # 按区域重建任务
    pickTask = Signal()             # 框选新任务（视频 / 整屏 / 窗口模式）
    pickVideo = Signal()            # 回放模式：换一个视频文件
    captureChanged = Signal()       # 采集参数变了：落盘 + 必要时重启采集
    viewChanged = Signal(str)       # 'overview' / 'zoom'
    framesToggled = Signal(bool)    # 桌面上的可移动边框 开/关
    zoomChanged = Signal()
    openSettings = Signal()
    collapse = Signal()

    def __init__(self, parent=None):
        super(SidePanel, self).__init__(parent)
        self.setObjectName('sidePanel')
        self.setMinimumWidth(228)
        self.setMaximumWidth(460)
        self._kind = 'video'
        self._locked = False
        self._region_del_btns = []
        self._build()

    # ------------------------------------------------------------------
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 10)
        outer.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(4)
        head.addWidget(_sec_title('设置'))
        head.addStretch(1)
        self.btn_collapse = QPushButton('»')
        self.btn_collapse.setObjectName('flat')
        self.btn_collapse.setFixedWidth(26)
        self.btn_collapse.setToolTip('收起侧栏，把宽度让给画面')
        self.btn_collapse.clicked.connect(self.collapse.emit)
        head.addWidget(self.btn_collapse)
        outer.addLayout(head)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        body = QWidget()
        self.body_lay = QVBoxLayout(body)
        self.body_lay.setContentsMargins(0, 0, 2, 0)
        self.body_lay.setSpacing(8)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        self._build_capture()
        self._build_view()
        self._build_task()
        self.body_lay.addStretch(1)

    # ------------------------------------------------------------------
    def _build_capture(self):
        self.sec_capture = QWidget()
        lay = QVBoxLayout(self.sec_capture)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_sec_title('采集'))
        self.lbl_source = QLabel('来源：—')
        self.lbl_source.setObjectName('hint')
        lay.addWidget(self.lbl_source)

        # ---- 视频类来源（摄像头 / 视频文件 / 网络流 / 外部推流）----
        self.w_video = QWidget()
        vl = QVBoxLayout(self.w_video)
        vl.setContentsMargins(0, 0, 0, 0)
        vl.setSpacing(4)
        self.lbl_video = QLabel('')
        self.lbl_video.setObjectName('hint')
        self.lbl_video.setWordWrap(True)
        vl.addWidget(self.lbl_video)
        h = QHBoxLayout()
        h.setSpacing(4)
        self.btn_pick_video = QPushButton('选择视频…')
        self.btn_pick_video.setToolTip('换一个用于回放调参的视频文件')
        # 只在"视频文件"来源下出现（见 load）；默认先藏起来，免得第一帧闪一下
        self.btn_pick_video.setVisible(False)
        self.btn_pick_video.clicked.connect(self.pickVideo.emit)
        h.addWidget(self.btn_pick_video)
        self.btn_more = QPushButton('更多设置…')
        self.btn_more.setObjectName('flat')
        self.btn_more.setToolTip('打开全局设置（来源、判据参数、通知、系统）')
        self.btn_more.clicked.connect(self.openSettings.emit)
        h.addWidget(self.btn_more)
        h.addStretch(1)
        vl.addLayout(h)
        lay.addWidget(self.w_video)

        # ---- 桌面采集 ----
        self.w_desk = QWidget()
        dl = QVBoxLayout(self.w_desk)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(6)

        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(QLabel('抓取'))
        self.cmb_scr_mode = QComboBox()
        self.cmb_scr_mode.addItem('整屏', 'full')
        self.cmb_scr_mode.addItem('多块区域', 'regions')
        self.cmb_scr_mode.addItem('指定窗口', 'window')
        self.cmb_scr_mode.currentIndexChanged.connect(self._on_mode_changed)
        row.addWidget(self.cmb_scr_mode, 1)
        dl.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        row2.addWidget(QLabel('间隔'))
        self.sp_scr_interval = QDoubleSpinBox()
        self.sp_scr_interval.setRange(0.1, 5.0)
        self.sp_scr_interval.setSingleStep(0.1)
        self.sp_scr_interval.setDecimals(1)
        self.sp_scr_interval.setSuffix(' 秒')
        self.sp_scr_interval.valueChanged.connect(lambda *_: self.captureChanged.emit())
        row2.addWidget(self.sp_scr_interval, 1)
        dl.addLayout(row2)

        # 多块区域
        self.w_regions = QWidget()
        rl = QVBoxLayout(self.w_regions)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(4)
        self.region_host = QWidget()
        self.region_lay = QVBoxLayout(self.region_host)
        self.region_lay.setContentsMargins(0, 0, 0, 0)
        self.region_lay.setSpacing(2)
        # 一条规则写在区域列表最上面：它说的是"这块列表怎么用"，
        # 放在勾选框下面会被读成"勾选框的说明"
        self.lbl_region_rule = _hint('一块区域 = 一个任务')
        self.lbl_region_rule.setToolTip(
            '框选了几块，软件里就分屏显示几块，每块各自是一个监测任务；'
            '画面区不再需要二次框选')
        rl.addWidget(self.lbl_region_rule)
        rl.addWidget(self.region_host)
        self.lbl_regions_empty = _hint('还没框区域。点下面的按钮，在屏幕上连续拖出要监视的几块。')
        rl.addWidget(self.lbl_regions_empty)
        self.ck_frames = QCheckBox('桌面上留边框')
        self.ck_frames.setChecked(True)
        self.ck_frames.setToolTip('框完在屏幕上留一道虚线框：拖它挪位置、拖边角改大小，'
                                  '右键可删除。边框不会被截进监测画面')
        self.ck_frames.toggled.connect(self.framesToggled.emit)
        rl.addWidget(self.ck_frames)

        hb = QHBoxLayout()
        hb.setSpacing(4)
        self.btn_pick_regions = QPushButton('添加区域…')
        self.btn_pick_regions.setObjectName('primary')
        self.btn_pick_regions.setToolTip('铺一层全屏遮罩，可连续拖出多块；右键删掉一块，Enter 完成')
        self.btn_pick_regions.clicked.connect(self.pickRegions.emit)
        hb.addWidget(self.btn_pick_regions, 1)
        dl.addLayout(hb)
        dl.addWidget(self.w_regions)

        # 指定窗口
        self.w_window = QWidget()
        wl = QVBoxLayout(self.w_window)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setSpacing(4)
        hw = QHBoxLayout()
        hw.setSpacing(4)
        self.cmb_scr_window = QComboBox()
        self.cmb_scr_window.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.cmb_scr_window.setToolTip('列出当前可见窗口；被别的窗口挡住也不影响抓取')
        self.cmb_scr_window.currentIndexChanged.connect(
            lambda *_: self.captureChanged.emit())
        hw.addWidget(self.cmb_scr_window, 1)
        self.btn_win_refresh = QPushButton('刷新')
        self.btn_win_refresh.setObjectName('flat')
        self.btn_win_refresh.setToolTip('新开了窗口、或窗口标题变了，点一下重新列出')
        self.btn_win_refresh.clicked.connect(self._on_refresh_clicked)
        hw.addWidget(self.btn_win_refresh)
        wl.addLayout(hw)
        dl.addWidget(self.w_window)

        self.lbl_desk_hint = _hint('')
        dl.addWidget(self.lbl_desk_hint)
        lay.addWidget(self.w_desk)
        self.body_lay.addWidget(self.sec_capture)

    # ------------------------------------------------------------------
    def _build_view(self):
        self.sec_view = QWidget()
        lay = QVBoxLayout(self.sec_view)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_sec_title('画面'))

        vb = QHBoxLayout()
        vb.setSpacing(4)
        self.btn_overview = QPushButton('整幅')
        self.btn_overview.setCheckable(True)
        self.btn_overview.setChecked(True)
        self.btn_overview.setToolTip('整幅画面 + 区域框（Ctrl+1）')
        self.btn_overview.clicked.connect(self._on_primary_view)
        self.btn_zoom = QPushButton('分块放大')
        self.btn_zoom.setCheckable(True)
        self.btn_zoom.setToolTip('把每块区域单独放大成卡片（Ctrl+2）')
        self.btn_zoom.clicked.connect(lambda: self.viewChanged.emit('zoom'))
        vb.addWidget(self.btn_overview, 1)
        vb.addWidget(self.btn_zoom, 1)
        lay.addLayout(vb)

        # 只有分块放大才用得上：列数 / 卡片大小 / 过滤
        self.w_zoom = QWidget()
        zl = QVBoxLayout(self.w_zoom)
        zl.setContentsMargins(0, 0, 0, 0)
        zl.setSpacing(4)
        r1 = QHBoxLayout()
        r1.setSpacing(6)
        r1.addWidget(QLabel('列数'))
        self.cmb_cols = QComboBox()
        for n in (1, 2, 3, 4):
            self.cmb_cols.addItem('%d 列' % n, n)
        self.cmb_cols.setToolTip('每行放几块。列数越少，单块越大，细节越清楚')
        self.cmb_cols.currentIndexChanged.connect(lambda *_: self.zoomChanged.emit())
        r1.addWidget(self.cmb_cols, 1)
        zl.addLayout(r1)
        r2 = QHBoxLayout()
        r2.setSpacing(6)
        r2.addWidget(QLabel('大小'))
        self.sld_zoom = QSlider(Qt.Horizontal)
        self.sld_zoom.setRange(50, 200)
        self.sld_zoom.setSingleStep(10)
        self.sld_zoom.setToolTip('卡片高度倍率：往右拉就把画面继续放大')
        self.sld_zoom.valueChanged.connect(lambda *_: self.zoomChanged.emit())
        r2.addWidget(self.sld_zoom, 1)
        self.lbl_zoom = QLabel('100%')
        self.lbl_zoom.setObjectName('hint')
        self.lbl_zoom.setFixedWidth(38)
        r2.addWidget(self.lbl_zoom)
        zl.addLayout(r2)
        self.ck_only_bad = QCheckBox('只看异常')
        self.ck_only_bad.setToolTip('只留判定为异常的区域')
        self.ck_only_bad.toggled.connect(lambda *_: self.zoomChanged.emit())
        zl.addWidget(self.ck_only_bad)
        self.ck_hide_off = QCheckBox('隐藏停用')
        self.ck_hide_off.setToolTip('跳过已停用的任务')
        self.ck_hide_off.toggled.connect(lambda *_: self.zoomChanged.emit())
        zl.addWidget(self.ck_hide_off)
        lay.addWidget(self.w_zoom)
        self.body_lay.addWidget(self.sec_view)

    # ------------------------------------------------------------------
    def _build_task(self):
        self.sec_task = QWidget()
        lay = QVBoxLayout(self.sec_task)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(_sec_title('任务'))

        self.btn_add = QPushButton('框选新任务')
        self.btn_add.setToolTip('点一下后鼠标变十字，在画面上拖出要监测的区域；Esc 取消')
        self.btn_add.clicked.connect(self.pickTask.emit)
        lay.addWidget(self.btn_add)

        self.w_region_tasks = QWidget()
        rl = QVBoxLayout(self.w_region_tasks)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(4)
        self.btn_region_tasks = QPushButton('按区域重建任务')
        self.btn_region_tasks.setObjectName('flat')
        self.btn_region_tasks.setToolTip('删除现有区域任务，按当前区域重新生成一套（判据参数回到默认）')
        self.btn_region_tasks.clicked.connect(self.regionTasks.emit)
        rl.addWidget(self.btn_region_tasks, 0, Qt.AlignLeft)
        lay.addWidget(self.w_region_tasks)
        self.body_lay.addWidget(self.sec_task)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def set_context(self, kind):
        """kind: video / desk_full / desk_regions / desk_window"""
        self._kind = kind
        desk = kind.startswith('desk')
        regions = (kind == 'desk_regions')
        self.w_video.setVisible(not desk)
        self.w_desk.setVisible(desk)
        self.w_regions.setVisible(regions)
        self.w_window.setVisible(kind == 'desk_window')
        self.btn_add.setVisible(not regions)
        self.w_region_tasks.setVisible(regions)
        # 多块区域模式没有"整幅"可言：帧就是整屏，显示的是框出来的那几块，
        # 所以这个按钮变成"分屏"，语义跟着模式走，不另加一排按钮占地方。
        self.btn_overview.setText('分屏' if regions else '整幅')
        self.btn_overview.setToolTip(
            '每块区域一个小窗，只显示框选的画面（Ctrl+1）' if regions
            else '整幅画面 + 区域框（Ctrl+1）')
        self.btn_zoom.setText('放大看细节' if regions else '分块放大')
        self.btn_zoom.setToolTip(
            '把某块单独放大成卡片，用来核对字清不清楚（Ctrl+2）' if regions
            else '把每块区域单独放大成卡片（Ctrl+2）')
        self._update_hint(kind)
        if desk:
            self.lbl_source.setText({
                'desk_full': '来源：桌面 · 整屏',
                'desk_regions': '来源：桌面 · 多块区域',
                'desk_window': '来源：桌面 · 指定窗口',
            }.get(kind, '来源：桌面'))

    def _on_primary_view(self):
        self.viewChanged.emit('tiles' if self._kind == 'desk_regions'
                              else 'overview')

    def _update_hint(self, kind):
        if kind == 'desk_full':
            self.lbl_desk_hint.setText('抓整个显示器。旁边开着别的软件时会一起进画面，'
                                       '建议改成"多块区域"或"指定窗口"。')
        elif kind == 'desk_window':
            self.lbl_desk_hint.setText('只抓这个窗口，被别的窗口挡住也不影响。')
        elif kind == 'desk_regions':
            # 规则已写在区域列表上方，这里不再重复
            self.lbl_desk_hint.setText('')
        else:
            self.lbl_desk_hint.setText('')

    def set_view(self, name):
        zoom = (name == 'zoom')
        self.btn_zoom.setChecked(zoom)
        self.btn_overview.setChecked(not zoom)
        self.w_zoom.setVisible(zoom)

    def set_frames(self, on):
        """外部（工具栏"边框"按钮）改了这个开关：同步勾选框，且不再回发信号。"""
        self.ck_frames.blockSignals(True)
        self.ck_frames.setChecked(bool(on))
        self.ck_frames.blockSignals(False)

    def set_locked(self, on):
        """锁定：把"能改区域"的入口都置灰（框选、添加、重建、逐行删除）。

        只灰不隐藏——按钮突然消失会让人以为功能被删了；灰着还能点开 tooltip
        看到"先解锁"，比什么都没有强。
        """
        self._locked = bool(on)
        self.btn_add.setEnabled(not self._locked)
        self.btn_pick_regions.setEnabled(not self._locked)
        self.btn_region_tasks.setEnabled(not self._locked)
        for b in self._region_del_btns:
            b.setEnabled(not self._locked)

    def set_regions(self, regions):
        """regions: [{'id','rect','name'}]，name 是它对应任务的名字。"""
        while self.region_lay.count():
            it = self.region_lay.takeAt(0)
            w = it.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        for i, r in enumerate(regions, 1):
            rect = r.get('rect') or [0, 0, 0, 0]
            row = QFrame()
            row.setObjectName('taskRow')
            h = QHBoxLayout(row)
            h.setContentsMargins(8, 3, 4, 3)
            h.setSpacing(4)
            name = QLabel(r.get('name') or ('区域 %d' % i))
            name.setToolTip('第 %d 块：屏幕上 x %.1f%%  y %.1f%%  %.1f%% × %.1f%%'
                            % (i, rect[0] * 100, rect[1] * 100,
                               rect[2] * 100, rect[3] * 100))
            h.addWidget(name, 1)
            btn = QPushButton('×')
            btn.setObjectName('flat')
            btn.setFixedWidth(22)
            btn.setToolTip('删掉这块区域（它对应的任务也会一起删掉）')
            rid = r.get('id') or ''
            btn.clicked.connect(lambda _=False, k=rid: self.removeRegion.emit(k))
            h.addWidget(btn)
            self.region_lay.addWidget(row)
        self.lbl_regions_empty.setVisible(not regions)
        # 逐行删除按钮：锁定时不重建列表也要保持禁用（列表可能刚刷新过）
        self._region_del_btns = [self.region_lay.itemAt(i).widget().findChildren(QPushButton)[0]
                                 for i in range(self.region_lay.count())]
        for b in self._region_del_btns:
            b.setEnabled(not self._locked)

    # ------------------------------------------------------------------
    def reload_windows(self, keep=True):
        """列一遍当前可见窗口；keep=True 尽量保留原来选中的那一项。

        这里**不发** captureChanged：刷新列表本身不是配置变更，
        而它在界面同步（load）里也会被调用，发信号会导致"同步一次就重启采集"。
        """
        from ..source import winsnap
        old = self.cmb_scr_window.currentData() or {}
        old_hwnd = int(old.get('hwnd') or 0)
        old_title = str(old.get('title') or '')
        self.cmb_scr_window.blockSignals(True)
        self.cmb_scr_window.clear()
        wins = winsnap.list_windows() if winsnap.IS_WINDOWS else []
        for it in wins:
            self.cmb_scr_window.addItem('%s' % it['title'], it)
        if not wins:
            self.cmb_scr_window.addItem('（没有可选窗口，请改用多块区域）', {})
        idx = -1
        for i in range(self.cmb_scr_window.count()):
            d = self.cmb_scr_window.itemData(i) or {}
            if old_hwnd and d.get('hwnd') == old_hwnd:
                idx = i
                break
        if idx < 0 and old_title:
            for i in range(self.cmb_scr_window.count()):
                d = self.cmb_scr_window.itemData(i) or {}
                if old_title and old_title in str(d.get('title', '')):
                    idx = i
                    break
        self.cmb_scr_window.setCurrentIndex(max(0, idx))
        self.cmb_scr_window.blockSignals(False)

    def _on_refresh_clicked(self):
        self.reload_windows(keep=True)
        self.captureChanged.emit()

    # ------------------------------------------------------------------
    def load(self, cfg):
        """把配置灌进面板（不触发信号：构造/外部改动时同步用）。"""
        src = (cfg or {}).get('source') or {}
        kind = src.get('type') or 'usb'
        self.lbl_source.setText('来源：%s' % SOURCE_LABELS.get(kind, kind))
        rp = src.get('replay') or {}
        if kind == 'replay':
            path = rp.get('path') or ''
            self.lbl_video.setText('视频：%s' % (os_basename(path) or '未选择'))
        elif kind == 'usb':
            u = src.get('usb') or {}
            self.lbl_video.setText('摄像头 %s · %s×%s · %s fps'
                                   % (u.get('index', 0), u.get('width', 1920),
                                      u.get('height', 1080), u.get('fps', 10)))
        elif kind == 'stream':
            url = (src.get('stream') or {}).get('url') or ''
            self.lbl_video.setText('流：%s' % (url or '未填写地址（去「更多设置…」里填）'))
        else:
            # 外部推流没有"本机可选的源"，必须说清看点在哪，否则用户会一直等画面
            self.lbl_video.setText('外部推流：由其它程序调用接口推画面进来，'
                                   '本机不主动取流（用法见「更多设置…」）')
        # 「选择视频…」只对"视频文件"有意义：USB / 网络流 / 外部推流的画面都不来自
        # 本机文件。早前它常驻，USB 模式下也摆着，看着像"要先上传一段视频"。
        self.btn_pick_video.setVisible(kind == 'replay')

        sc = src.get('screen') or {}
        widgets = (self.cmb_scr_mode, self.sp_scr_interval, self.ck_frames)
        for w in widgets:
            w.blockSignals(True)
        midx = self.cmb_scr_mode.findData(sc.get('mode', 'full') or 'full')
        self.cmb_scr_mode.setCurrentIndex(max(0, midx))
        self.sp_scr_interval.setValue(float(sc.get('interval', 0.2) or 0.2))
        # 边框开关跟着"窗口偏好"走（它只影响显示，不属于采集范围）
        self.ck_frames.setChecked(bool((cfg.get('window') or {}).get(
            'screen_frames', True)))
        for w in widgets:
            w.blockSignals(False)
        if self.cmb_scr_mode.currentData() == 'window':
            self.reload_windows(keep=True)
        self.set_context(self.context_kind(cfg))

    @staticmethod
    def context_kind(cfg):
        src = (cfg or {}).get('source') or {}
        if (src.get('type') or '') != 'screen':
            return 'video'
        mode = (src.get('screen') or {}).get('mode') or 'full'
        return {'full': 'desk_full', 'regions': 'desk_regions',
                'window': 'desk_window'}.get(mode, 'desk_full')

    # ------------------------------------------------------------------
    def _on_mode_changed(self, *_args):
        mode = self.cmb_scr_mode.currentData() or 'full'
        if mode == 'window' and self.cmb_scr_window.count() == 0:
            self.reload_windows(keep=True)
        # 显隐与文案统一走 set_context，避免"这里改一套、那里改一套"漏掉某组
        self.set_context('desk_' + ('regions' if mode == 'regions' else
                                    'window' if mode == 'window' else 'full'))
        self.captureChanged.emit()

    def capture(self):
        """面板上的采集参数（合并进 cfg['source']['screen']）。"""
        d = self.cmb_scr_window.currentData() or {}
        return {'mode': self.cmb_scr_mode.currentData() or 'full',
                'interval': float(self.sp_scr_interval.value()),
                'hwnd': int(d.get('hwnd') or 0),
                'title': str(d.get('title') or '')}

    def zoom_params(self):
        return {'cols': int(self.cmb_cols.currentData() or 2),
                'scale': int(self.sld_zoom.value()),
                'only_bad': bool(self.ck_only_bad.isChecked()),
                'hide_off': bool(self.ck_hide_off.isChecked())}

    def load_zoom(self, win):
        for w in (self.cmb_cols, self.sld_zoom, self.ck_only_bad, self.ck_hide_off):
            w.blockSignals(True)
        self.cmb_cols.setCurrentIndex(max(0, min(3, int(win.get('zoom_cols', 2) or 2) - 1)))
        self.sld_zoom.setValue(int(win.get('zoom_scale', 100) or 100))
        self.ck_only_bad.setChecked(bool(win.get('zoom_only_bad', False)))
        self.ck_hide_off.setChecked(bool(win.get('zoom_hide_off', False)))
        for w in (self.cmb_cols, self.sld_zoom, self.ck_only_bad, self.ck_hide_off):
            w.blockSignals(False)
        self.lbl_zoom.setText('%d%%' % self.sld_zoom.value())


def os_basename(path):
    if not path:
        return ''
    return path.replace('\\', '/').split('/')[-1]
