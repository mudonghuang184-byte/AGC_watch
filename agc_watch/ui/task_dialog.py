# -*- coding: utf-8 -*-
"""单个任务的配置弹窗：分页填参数，每个判据一页。

V3 起几个判据用"可勾选"呈现——勾上才参与判定。
V10 起改成选项卡：一页一件事（基本 / 卡死 / 状态 / 文字），
没勾的判据只有一行开关，点进哪页才展开哪页的参数；
长说明一律收进 tooltip，页面上只留一句短提示。

V11（2026-12-12）：删掉"指令时间"判据；**采样时间 T_s 与判断时长 D 都搬到
任务里**（基本页放 T_s，各判据页放自己的 D）。以前全局设置里那个"默认判定
时长 D"只是新任务的初值，老任务写进配置后就不再读它，改了看着没反应——
这就是现场说的"D 改不了，改完又变回 121"。
"""

import copy
import math
import os

import cv2
import numpy as np
from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFileDialog, QFormLayout, QHBoxLayout, QLabel,
                               QLineEdit, QMessageBox, QPushButton,
                               QSlider, QSpinBox, QStackedWidget, QTabWidget,
                               QVBoxLayout, QWidget)

from ..config import (CHECK_ORDER, D_OVER_T_S, FREEZE_MIN_D, KIND_FREEZE,
                      KIND_STATE, KIND_TEXT, KIND_NAMES, MIN_COOLDOWN,
                      checks_on, default_checks)
from ..vision import appearance
from ..vision import ocr as ocr_mod
from ..vision import refcmp
from ..vision import roi as roi_mod
from ..vision.state import dominant_color

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TPLDIR = os.path.join(ROOT, 'templates')


def _hint(text):
    lab = QLabel(text)
    lab.setObjectName('hint')
    lab.setWordWrap(True)
    return lab


def _rule():
    """一条淡分隔线。用 QLabel 画，免得多引一个 QFrame。"""
    lab = QLabel()
    lab.setFixedHeight(1)
    lab.setStyleSheet('background:#E5E7EB;')
    return lab


def _np_to_pixmap(bgr, max_w=260):
    if bgr is None or bgr.size == 0:
        return None
    h, w = bgr.shape[:2]
    scale = min(1.0, float(max_w) / max(1, w))
    if scale < 1.0:
        bgr = cv2.resize(bgr, (int(w * scale), int(h * scale)),
                         interpolation=cv2.INTER_AREA)
    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
    rgb = rgb.copy()
    h, w = rgb.shape[:2]
    img = QImage(rgb.data, w, h, 3 * w, QImage.Format_RGB888)
    return QPixmap.fromImage(img.copy())


class TaskDialog(QDialog):
    def __init__(self, task, cfg, frame_provider=None, parent=None):
        super(TaskDialog, self).__init__(parent)
        self.setWindowTitle('任务配置')
        self.setMinimumWidth(600)
        self.task = copy.deepcopy(task)
        self.task.setdefault('checks', default_checks())
        base = default_checks()
        for kind in CHECK_ORDER:
            c = dict(base[kind])
            c.update(self.task['checks'].get(kind) or {})
            self.task['checks'][kind] = c
        self.cfg = cfg
        self.frame_provider = frame_provider
        self._build()
        self._load()
        self._apply_size()

    # ------------------------------------------------------------------
    def _build(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(8)

        # 一页一件事。以前四组判据参数全摊在同一页，一屏十几行、上百字说明，
        # 改一个数要上下翻半天；现在按"基本 / 卡死 / 状态 / 文字"分页，
        # 没勾的判据只有一行开关，点进哪页才展开哪页的参数。
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._page_basic(), '基本')
        self.tabs.addTab(self._group_freeze(), '数据卡死')
        self.tabs.addTab(self._group_state(), '状态变化')
        self.tabs.addTab(self._group_text(), '特定文字')
        root.addWidget(self.tabs, 1)

        # 判据勾选状态直接标在页签上（●=已启用），不用逐页点开确认
        self._tab_checks = [(1, self.g_freeze, '数据卡死'),
                            (2, self.g_state, '状态变化'),
                            (3, self.g_text, '特定文字')]
        for _idx, box, _title in self._tab_checks:
            box.toggled.connect(self._refresh_tab_titles)
        self._refresh_tab_titles()

        self.lbl_warn = QLabel('')
        self.lbl_warn.setWordWrap(True)
        self.lbl_warn.setStyleSheet('color:#A32D2D;')
        self.lbl_warn.setVisible(False)
        root.addWidget(self.lbl_warn)

        btns = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        btns.button(QDialogButtonBox.Ok).setText('保存')
        btns.button(QDialogButtonBox.Ok).setObjectName('primary')
        btns.button(QDialogButtonBox.Cancel).setText('取消')
        btns.accepted.connect(self.accept)
        btns.rejected.connect(self.reject)
        root.addWidget(btns)

    def _apply_size(self):
        """高度按"最高的那一页"定，别按当前页：否则每切一次页签弹窗就变高变矮。

        只在打开时和"判定方式"换页之后重算（换页会让内嵌的堆叠页变高变矮）。
        """
        avail = int(self.screen().availableGeometry().height() * 0.86)
        page_h = max(self.tabs.widget(i).sizeHint().height()
                     for i in range(self.tabs.count()))
        h = page_h + self.tabs.tabBar().sizeHint().height() + 104
        self.resize(620, int(min(avail, max(400, h))))

    # ------------------------------------------------------------------
    def _sync_limits(self, *_args):
        """按采样时间 T_s 收窄各判据"判断时长 D"的下限。

        口径和 config.normalize_timing 是同一套，只是这里提前在界面上挡住：
          · 任何判据 D ≥ 3×T_s —— 判定窗口里至少采到两次，不让单次噪声定生死；
          · 卡死 D ≥ 121 秒 —— 调度指令一分钟一条，窗口短于两分钟会把
            "一分钟才刷一次"的正常画面判成卡死。

        下限一抬，原来的值可能被顶上去（QSpinBox 自己会夹），这跟保存时
        normalize_timing 的自动修正一致，用户看到的数就是最终生效的数。
        """
        ts = float(self.sp_task_ts.value())
        need = int(math.ceil(ts * D_OVER_T_S))
        f_min = max(FREEZE_MIN_D, need)

        sp_d = getattr(self, 'sp_d', None)
        if sp_d is not None:
            sp_d.setMinimum(f_min)
            sp_d.setToolTip(
                '区域在这段时间内一直没变化，即判定为数据卡死。\n'
                '不得小于 %d 秒：调度指令一分钟一条，窗口短于两分钟会把'
                '"一分钟才刷一次"的正常画面误判成卡死。\n'
                '当前采样时间 %.0f 秒，本页下限 %d 秒。' % (FREEZE_MIN_D, ts, f_min))
        sp_gs = getattr(self, 'sp_gs_d', None)
        if sp_gs is not None:
            sp_gs.setMinimum(max(1, need))
            sp_gs.setToolTip(
                '异常状态要持续这么久才认账，防单帧闪烁。\n'
                '不得小于 3 倍采样时间（当前 %d 秒），否则判定窗口里采不满两次，'
                '一次采样就定生死。' % need)
        self._refresh_time_note()

    def _refresh_time_note(self):
        """把"自动改过什么"摊在基本页上，别让用户改完发现数字自己变了。"""
        lab = getattr(self, 'lbl_time_note', None)
        if lab is None:
            return
        lines = []
        ts = float(self.sp_task_ts.value())
        if ts >= 60 and abs(ts % 60) < 1e-6:
            lines.append('采样时间 %.0f 秒是 60 的整数倍，保存时会自动改成 %.0f 秒，'
                         '避免与整分钟下发的调度周期共振。' % (ts, ts - 1))
        for txt in getattr(self, '_notes', []):
            if txt and txt not in lines:
                lines.append(txt)
        lab.setText('\n'.join(lines))
        lab.setVisible(bool(lines))

    # ------------------------------------------------------------------
    def _page_basic(self):
        """名称、位置、是否启用、提醒间隔——跟"监测什么"无关的那几项。"""
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        form = QFormLayout()
        form.setSpacing(8)
        self.ed_name = QLineEdit()
        self.ed_name.setPlaceholderText('给这块区域起个名字，例如"时钟秒位"')
        form.addRow('区域名称', self.ed_name)
        self.ed_size = QLabel('—')
        form.addRow('区域位置', self.ed_size)

        # 采样时间：这条任务多久看一次画面。以前是全局一个 T_s，改它等于把所有
        # 任务一起改；现场需要"卡死看密一点、压板看疏一点"，所以搬到任务上。
        self.sp_task_ts = QSpinBox()
        self.sp_task_ts.setRange(2, 600)
        self.sp_task_ts.setSingleStep(1)
        self.sp_task_ts.setSuffix(' 秒')
        self.sp_task_ts.setToolTip(
            '这条任务多久采样一次（判据多久看一次画面）。\n'
            '卡死判据要密一点（5~10 秒）；压板这类保持型状态可以放到 30 秒。\n'
            '60 的整数倍会被自动挪开 1 秒，避免与秒位/分钟位混叠。')
        self.sp_task_ts.valueChanged.connect(self._sync_limits)
        form.addRow('采样时间 T_s', self.sp_task_ts)

        self.sp_cool = QSpinBox()
        self.sp_cool.setRange(MIN_COOLDOWN, 3600)
        self.sp_cool.setSingleStep(60)
        self.sp_cool.setSuffix(' 秒')
        self.sp_cool.setToolTip('这条异常还在持续时，隔多久再提醒一次。\n'
                                '最短 1 分钟：10 秒重弹会让值班觉得"弹窗关不掉"。\n'
                                '异常出现的那一刻立刻报警，不受它影响。')
        form.addRow('下一次报警间隔', self.sp_cool)
        lay.addLayout(form)

        self.lbl_time_note = QLabel('')
        self.lbl_time_note.setWordWrap(True)
        self.lbl_time_note.setStyleSheet('color:#8A5A00;')
        self.lbl_time_note.setVisible(False)
        lay.addWidget(self.lbl_time_note)

        lay.addWidget(_hint('判断时长在各判据页里设：卡死不得小于 121 秒，'
                            '其它判据可以更短，但都要 ≥3 倍采样时间。'))

        self.ck_enabled = QCheckBox('启用这个区域（取消勾选则只保留配置，不参与判定）')
        lay.addWidget(self.ck_enabled)

        self.lbl_summary = QLabel('')
        self.lbl_summary.setWordWrap(True)
        self.lbl_summary.setStyleSheet('color:#5B48C8;background:#F7F4FE;'
                                       'border:1px solid #EDE7FD;border-radius:6px;'
                                       'padding:6px 8px;')
        lay.addWidget(self.lbl_summary)
        lay.addStretch(1)
        return w

    # ------------------------------------------------------------------
    def _group(self, title, kind):
        """判据页顶部的开关。返回 QCheckBox —— 它的 checked 就是"启用本判据"。"""
        box = QCheckBox('启用「%s」判据' % title)
        box.setChecked(bool(self.task['checks'][kind].get('on')))
        return box

    def _page_lay(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(12, 12, 12, 8)
        lay.setSpacing(8)
        return w, lay

    def _refresh_tab_titles(self, *_args):
        """页签标题标出勾选状态；"基本"页再给一句当前监测项汇总。"""
        if not getattr(self, '_tab_checks', None):
            return
        names = []
        for idx, box, title in self._tab_checks:
            on = box.isChecked()
            self.tabs.setTabText(idx, ('● ' if on else '') + title)
            if on:
                names.append(title)
        if getattr(self, 'lbl_summary', None) is not None:
            self.lbl_summary.setText(
                ('当前监测：' + ' + '.join(names)) if names
                else '当前没有勾选任何监测项（保存前请至少勾一项）')

    # ------------------------------------------------------------------
    def _group_freeze(self):
        w, lay = self._page_lay()
        self.g_freeze = self._group('数据卡死', KIND_FREEZE)
        lay.addWidget(self.g_freeze)

        form = QFormLayout()
        self.sp_d = QSpinBox()
        # 下限是"卡死 121 秒"和"3 倍采样时间"里更大的那个，由 _sync_limits 维护；
        # 这里先给个保守初值，_load 之后会按任务真实 T_s 重算。
        self.sp_d.setRange(FREEZE_MIN_D, 3600)
        self.sp_d.setSingleStep(10)
        self.sp_d.setSuffix(' 秒')
        self.sp_d.setToolTip('区域在这段时间内一直没变化，即判定为数据卡死')
        form.addRow('判定时长 D', self.sp_d)
        lay.addLayout(form)

        # 文字证据：把整块区域的字抽出来。
        # 现场原话："时间列一分钟只会改变一个数字，但其他数值会下发，
        # 希望把整个框选的画面信息提取，然后可视化，同时作为判断画面卡死的依据。"
        self.ck_freeze_text = QCheckBox('同时抽取区域文字（显示在画面下方，并作为卡死佐证）')
        self.ck_freeze_text.setToolTip(
            '勾上后每次采样会把这块区域的多行文字识别出来：\n'
            '· 摆到画面下方，不用眯眼看糊图也知道现在写着什么；\n'
            '· 文字确认变了 = 画面还活着，能兜住"大区域里只跳一个数字"造成的误报。\n'
            '抽不出字不影响判定（照旧按像素帧差走），界面会显示"读不出"。')
        lay.addWidget(self.ck_freeze_text)

        row = QHBoxLayout()
        row.addWidget(QLabel('抽取间隔'))
        self.sp_freeze_every = QSpinBox()
        self.sp_freeze_every.setRange(0, 600)
        self.sp_freeze_every.setSingleStep(5)
        self.sp_freeze_every.setSpecialValueText('跟随采样周期')
        self.sp_freeze_every.setSuffix(' 秒')
        self.sp_freeze_every.setToolTip('抽文字要走 OCR，比帧差慢；区域大或机器慢时可以放宽。'
                                        '0 = 每个采样周期抽一次')
        row.addWidget(self.sp_freeze_every, 1)
        lay.addLayout(row)

        lay.addWidget(_hint('框"每秒都在变"的位置（时钟秒位、刷新计数）；'
                            '框几秒才变一次的数据（有功功率）要加大 D。'))
        self.lbl_freeze_note = QLabel('')
        self.lbl_freeze_note.setWordWrap(True)
        self.lbl_freeze_note.setStyleSheet('color:#8A5A00;')
        self.lbl_freeze_note.setVisible(False)
        lay.addWidget(self.lbl_freeze_note)
        lay.addStretch(1)
        self._wire(self.g_freeze, self._freeze_widgets())
        return w

    def _freeze_widgets(self):
        return [self.sp_d, self.ck_freeze_text, self.sp_freeze_every]

    def _group_state(self):
        w, lay = self._page_lay()
        self.g_state = self._group('状态变化', KIND_STATE)
        lay.addWidget(self.g_state)

        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_state_mode = QComboBox()
        # 顺序就是"越靠前越推荐"。外观基线放第一位：现场压板退出不止绿变红，
        # 还有变灰/变黄/灭灯，按颜色枚举注定漏。
        self.cmb_state_mode.addItem('按外观变化判别（不挑颜色，推荐）', 'appear')
        self.cmb_state_mode.addItem('按颜色判别（绿＝投入，红＝退出）', 'color')
        self.cmb_state_mode.addItem('与"正确状态"图片比对', 'ref')
        self.cmb_state_mode.currentIndexChanged.connect(self._on_state_mode_changed)
        form.addRow('判定方式', self.cmb_state_mode)
        self.sp_gs_d = QSpinBox()
        # 状态判据的"持续多久才认账"。V8 起用秒而不是"N 个采样周期"：
        # 周期一改，周期数跟着变，用户根本算不清到底等了多久。
        self.sp_gs_d.setRange(3, 3600)
        self.sp_gs_d.setSingleStep(5)
        self.sp_gs_d.setSuffix(' 秒')
        self.sp_gs_d.setToolTip('异常状态要持续这么久才认账，防单帧闪烁。')
        form.addRow('判定时长 D', self.sp_gs_d)

        self.ck_blob = QCheckBox('按色块目标判断（推荐）')
        self.ck_blob.setToolTip(
            '在框内找"压板样"的实心色块，按目标大小判投入/退出。\n'
            '关掉则退回整块 ROI 的绿/红像素占比。\n'
            '框大了一圈、边上带进告警条红字或绿色标题栏时，差别很明显：'
            '占比会被无关像素带偏，按目标比不会。')
        self.lbl_blob = QLabel('目标检测')
        form.addRow(self.lbl_blob, self.ck_blob)
        lay.addLayout(form)

        self.stack_state = QStackedWidget()
        self.stack_state.addWidget(self._page_state_appear())
        self.stack_state.addWidget(self._page_state_color())
        self.stack_state.addWidget(self._page_state_ref())
        lay.addWidget(self.stack_state)
        lay.addWidget(_hint('判不准时不会沉默：界面显示"不确定"或"未配置"，'
                            '并按警告提示一次。'))
        # 文字通道的可用性要在这里说清：OCR 不可用时外观判定照常，
        # 但"同时核对状态文字"这一路会静默失效——不说清楚就等于骗人。
        st = ocr_mod.status()
        if st.get('available'):
            self.lbl_hint_state.setText('文字通道可用：%s' % (st.get('note') or st['label']))
            self.lbl_hint_state.setStyleSheet('color:#6B7280;')
        else:
            self.lbl_hint_state.setText(
                '文字通道不可用（%s）：勾选后也只会按外观判，不影响其它功能'
                % (st.get('note') or st.get('label')))
            self.lbl_hint_state.setStyleSheet('color:#A32D2D;')
        lay.addStretch(1)
        self._wire(self.g_state, [self.cmb_state_mode, self.sp_gs_d,
                                  self.ck_blob, self.stack_state,
                                  self.ck_use_ref, self.w_aref])
        return w

    def _page_state_appear(self):
        """外观基线页：学一次"正常时长什么样"，之后只看变没变。

        这一页存在的理由：现场压板退出不止"绿变红"一种，还有变灰、变黄、
        变蓝、灯灭；再往里加颜色规则只会越来越乱。学一次正常外观就绕过了
        "哪种颜色算退出"这个永远答不全的问题。
        """
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        hint = _hint('框到压板指示物（连旁边状态文字一起框上也行），在"状态正确"时'
                     '点下面按钮学一次；之后只看变没变。')
        hint.setToolTip('不挑颜色：绿变红、变灰、变黄、变蓝、灯灭都能判出来。\n'
                        '学的是"指示物的外观"：颜色占比、明暗、面积、位置、形状。\n'
                        '同一块区域换了机位、改了窗口大小或框选位置，要重新学一次。\n'
                        '背景（底色、旁边的标题栏）不参与判定，框大一圈也不怕。')
        lay.addWidget(hint)

        row = QHBoxLayout()
        self.btn_base_take = QPushButton('取当前画面为正常')
        self.btn_base_take.setToolTip('把现在这一刻的外观记为"正常"。'
                                      '务必在压板处于期望状态时点这一下。')
        self.btn_base_take.clicked.connect(self._take_base)
        self.btn_base_clear = QPushButton('清除')
        self.btn_base_clear.clicked.connect(self._clear_base)
        row.addWidget(self.btn_base_take)
        row.addWidget(self.btn_base_clear)
        row.addStretch(1)
        lay.addLayout(row)

        self.lbl_base = QLabel('基线预览')
        self.lbl_base.setAlignment(Qt.AlignCenter)
        self.lbl_base.setMinimumHeight(64)
        self.lbl_base.setMaximumHeight(104)
        self.lbl_base.setStyleSheet('background:#FAFBFC;border:1px dashed #E5E7EB;'
                                    'border-radius:6px;color:#8A8F98;')
        lay.addWidget(self.lbl_base)

        self.lbl_base_info = QLabel('还没学正常外观')
        self.lbl_base_info.setWordWrap(True)
        self.lbl_base_info.setStyleSheet('color:#8A5A00;')
        lay.addWidget(self.lbl_base_info)

        form = QFormLayout()
        form.setSpacing(8)
        row2 = QHBoxLayout()
        self.sl_appear = QSlider(Qt.Horizontal)
        self.sl_appear.setRange(5, 90)
        self.sl_appear.valueChanged.connect(self._update_appear_thr)
        self.sl_appear.setToolTip('越小越灵敏（轻微色差就报），越大越迟钝。\n'
                                  '现场先按默认 0.35，误报多就调大、漏报就调小。')
        self.lbl_appear_thr = QLabel('0.35')
        self.lbl_appear_thr.setMinimumWidth(38)
        row2.addWidget(self.sl_appear, 1)
        row2.addWidget(self.lbl_appear_thr)
        form.addRow('变化阈值', row2)
        lay.addLayout(form)

        self.ck_hint = QCheckBox('同时核对状态文字（推荐）')
        self.ck_hint.setToolTip(
            '颜色可能会变灰、变暗、甚至灭灯，但状态文字一定会跟着变。\n'
            '两路一起表决：外观变 或 文字变 都算状态变化；两个都没变才放行。\n'
            '文字读不出时不拖累外观判定，也不会假装正常。')
        self.ck_hint.toggled.connect(lambda _on: self.ed_hint.setEnabled(self.ck_hint.isChecked()))
        lay.addWidget(self.ck_hint)

        row3 = QHBoxLayout()
        lab = QLabel('异常文字')
        lab.setMinimumWidth(52)
        row3.addWidget(lab)
        self.ed_hint = QLineEdit()
        self.ed_hint.setPlaceholderText('如 退出 / 闭锁 / 就地（出现即视为状态变化）')
        self.ed_hint.setToolTip('只填"不正常时出现"的那个词，别填正常时的词。\n'
                                '例如正常是"未闭锁"、退出后是"闭锁"，这里填"闭锁"。')
        row3.addWidget(self.ed_hint, 1)
        lay.addLayout(row3)

        self.lbl_hint_state = QLabel('')
        self.lbl_hint_state.setWordWrap(True)
        lay.addWidget(self.lbl_hint_state)

        # ---- 第三通道：与"正确状态"图片比对（可选）----
        # 它不是一个独立的判定方式，而是并到这一页一起表决：外观、图片、文字
        # 任一路说"变了"就报。默认关——整块 ROI 比像素，背景稍有变化就红。
        lay.addSpacing(4)
        lay.addWidget(_rule())
        self.ck_use_ref = QCheckBox('同时与"正确状态"图片比对（可选，最严格）')
        self.ck_use_ref.setToolTip(
            '把上传的图片当第二把尺子：整块区域比色度、绿红占比、结构相关。\n'
            '比外观基线严格得多——背景、旁边的标题栏、文字位置变了也算不一致，\n'
            '所以只在"这块画面本来就该一模一样"时开。\n'
            '换机位、改窗口大小、换分辨率后要重新上传；图片缺失时状态判据\n'
            '按"未配置"提示，不会假装在判。')
        self.ck_use_ref.toggled.connect(self._on_use_ref_toggled)
        lay.addWidget(self.ck_use_ref)

        self.w_aref = QWidget()
        ra = QVBoxLayout(self.w_aref)
        ra.setContentsMargins(0, 0, 0, 0)
        ra.setSpacing(4)
        r1 = QHBoxLayout()
        self.ed_aref = QLineEdit()
        self.ed_aref.setReadOnly(True)
        self.ed_aref.setPlaceholderText('尚未上传图片')
        r1.addWidget(self.ed_aref, 1)
        self.btn_aref_up = QPushButton('上传…')
        self.btn_aref_up.clicked.connect(lambda: self._upload_ref(True))
        r1.addWidget(self.btn_aref_up)
        ra.addLayout(r1)

        r2 = QHBoxLayout()
        self.btn_aref_take = QPushButton('取当前画面为图')
        self.btn_aref_take.clicked.connect(lambda: self._take_ref(True))
        self.btn_aref_clear = QPushButton('清除')
        self.btn_aref_clear.clicked.connect(self._clear_aref)
        r2.addWidget(self.btn_aref_take)
        r2.addWidget(self.btn_aref_clear)
        r2.addStretch(1)
        ra.addLayout(r2)

        r3 = QHBoxLayout()
        r3.addWidget(QLabel('允许差异'))
        self.sl_aref = QSlider(Qt.Horizontal)
        self.sl_aref.setRange(2, 80)
        self.sl_aref.setToolTip('差异小于等于这个值算"一致"。默认 0.25：'
                                '现场噪声实测差异小于 0.05，留有 5 倍余量')
        self.sl_aref.valueChanged.connect(self._on_aref_thr)
        self.lbl_aref_thr = QLabel('0.25')
        self.lbl_aref_thr.setMinimumWidth(38)
        r3.addWidget(self.sl_aref, 1)
        r3.addWidget(self.lbl_aref_thr)
        ra.addLayout(r3)
        lay.addWidget(self.w_aref)
        self.w_aref.setVisible(False)
        return w

    def _on_use_ref_toggled(self, on):
        """开/关图片通道：参数行只在开着时出现，省掉一坨长期不用的控件。"""
        self.w_aref.setVisible(bool(on))
        if on and not (self._state_cfg().get('ref') or '').strip():
            self.lbl_hint_state.setText(
                '图片比对已开启，但还没有图片：请在上传后点"取当前画面为图"。'
                '没有图片时状态判据会显示"未配置"，并按警告提示一次。')
            self.lbl_hint_state.setStyleSheet('color:#8A5A00;')
        self._fit_stack(self.stack_state)
        QTimer.singleShot(0, self._apply_size)

    def _on_aref_thr(self, val):
        self.lbl_aref_thr.setText('%.2f' % (val / 100.0))
        # 两页两个滑条共用一份 ref_threshold：不跟着同步的话，
        # 用户在这页调到 0.40、切到另一页看见 0.25，会以为没生效。
        self.sl_ref.blockSignals(True)
        self.sl_ref.setValue(val)
        self.sl_ref.blockSignals(False)
        self.lbl_ref_thr.setText('%.2f' % (val / 100.0))

    def _clear_aref(self):
        """清掉图片通道引用的图，并顺手把开关关掉——
        留着一个"开着但没图"的配置，状态判据会一直报"未配置"。"""
        self._clear_ref()
        self.ck_use_ref.setChecked(False)
        self.lbl_hint_state.setText('已清除图片比对')
        self.lbl_hint_state.setStyleSheet('color:#8A8F98;')

    def _page_state_color(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_expect = QComboBox()
        self.cmb_expect.addItems(['投入', '退出'])
        form.addRow('期望状态', self.cmb_expect)
        lay.addLayout(form)

        cal = _hint('颜色标定可选：不标定也能判，标定后更抗反光和色偏。')
        cal.setToolTip('把光标移到 AGC 的绿色/红色压板上，点对应按钮记录当前颜色。\n'
                       '不标定也能判；标定后更容易在反光或色偏的现场区分。')
        lay.addWidget(cal)

        row = QHBoxLayout()
        self.sw_in = QLabel('投入色：未记录')
        self.sw_out = QLabel('退出色：未记录')
        for lab in (self.sw_in, self.sw_out):
            lab.setMinimumWidth(120)
            row.addWidget(lab)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        self.btn_in = QPushButton('记录当前为"投入"')
        self.btn_in.clicked.connect(lambda: self._capture_color('投入'))
        self.btn_out = QPushButton('记录当前为"退出"')
        self.btn_out.clicked.connect(lambda: self._capture_color('退出'))
        row2.addWidget(self.btn_in)
        row2.addWidget(self.btn_out)
        lay.addLayout(row2)
        return w

    def _page_state_ref(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)

        hint = _hint('上传或现取一张"正确状态"的截图，之后和它比：像 = 正常，明显不像 = 报警。')
        hint.setToolTip('参考图存成 png（无损，基线差异更小），换分辨率会自动缩放比对；\n'
                        '换了机位、改了窗口大小或区域长宽比，请重新上传。')
        lay.addWidget(hint)

        row = QHBoxLayout()
        self.ed_ref = QLineEdit()
        self.ed_ref.setReadOnly(True)
        self.ed_ref.setPlaceholderText('尚未上传参考图')
        row.addWidget(self.ed_ref, 1)
        self.btn_ref_up = QPushButton('上传图片…')
        self.btn_ref_up.setToolTip('从文件选择一张该区域的截图（png / jpg / bmp）')
        self.btn_ref_up.clicked.connect(self._upload_ref)
        row.addWidget(self.btn_ref_up)
        lay.addLayout(row)

        row2 = QHBoxLayout()
        self.btn_ref_take = QPushButton('取当前画面为参考图')
        self.btn_ref_take.setToolTip('直接把现在这块区域存成参考图。务必在"状态正确"的'
                                     '那一刻点，存下来的就是当时那一帧')
        self.btn_ref_take.clicked.connect(self._take_ref)
        self.btn_ref_clear = QPushButton('清除')
        self.btn_ref_clear.clicked.connect(self._clear_ref)
        row2.addWidget(self.btn_ref_take)
        row2.addWidget(self.btn_ref_clear)
        row2.addStretch(1)
        lay.addLayout(row2)

        self.lbl_ref = QLabel('参考图预览')
        self.lbl_ref.setAlignment(Qt.AlignCenter)
        self.lbl_ref.setMinimumHeight(72)
        self.lbl_ref.setStyleSheet('background:#FAFBFC;border:1px dashed #E5E7EB;'
                                   'border-radius:6px;color:#8A8F98;')
        lay.addWidget(self.lbl_ref)

        thr = QFormLayout()
        thr.setSpacing(8)
        row3 = QHBoxLayout()
        self.sl_ref = QSlider(Qt.Horizontal)
        self.sl_ref.setRange(2, 80)
        self.sl_ref.setToolTip('差异小于等于这个值判为"一致"，超过就判为"偏离"并报警。'
                               '现场噪声实测差异小于 0.05，默认 0.25 留有 5 倍余量')
        self.sl_ref.valueChanged.connect(self._update_ref_thr)
        self.lbl_ref_thr = QLabel('0.25')
        row3.addWidget(self.sl_ref, 1)
        row3.addWidget(self.lbl_ref_thr)
        thr.addRow('允许差异', row3)
        lay.addLayout(thr)

        row4 = QHBoxLayout()
        self.btn_ref_test = QPushButton('立即比对当前画面')
        self.btn_ref_test.clicked.connect(self._test_ref)
        row4.addWidget(self.btn_ref_test)
        row4.addStretch(1)
        lay.addLayout(row4)

        # 结果单独占一行：和按钮挤在一行时，580px 宽的弹窗里这句话会被折成
        # 三行并把按钮压扁，反而看不清最关键的"差异多少、算不算一致"
        self.lbl_ref_test = QLabel('')
        self.lbl_ref_test.setWordWrap(True)
        self.lbl_ref_test.setStyleSheet('color:#6B7280;')
        lay.addWidget(self.lbl_ref_test)
        return w

    def _group_text(self):
        w, lay = self._page_lay()
        self.g_text = self._group('特定文字', KIND_TEXT)
        lay.addWidget(self.g_text)

        form = QFormLayout()
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem('OCR 关键字（系统自带识别，推荐）', 'ocr')
        self.cmb_mode.addItem('模板比对（取图存模板，不看文字内容）', 'template')
        self.cmb_mode.currentIndexChanged.connect(self._on_mode_changed)
        form.addRow('识别方式', self.cmb_mode)
        lay.addLayout(form)

        self.stack = QStackedWidget()
        self.stack.addWidget(self._page_ocr())
        self.stack.addWidget(self._page_tpl())
        lay.addWidget(self.stack)

        form2 = QFormLayout()
        row3 = QHBoxLayout()
        self.sl_thr = QSlider(Qt.Horizontal)
        self.sl_thr.setRange(50, 99)
        self.sl_thr.setToolTip('与模板的相似度高于这个值就算"出现"。越低越宽松。')
        self.sl_thr.valueChanged.connect(self._update_thr)
        self.lbl_thr = QLabel('0.80')
        row3.addWidget(self.sl_thr, 1)
        row3.addWidget(self.lbl_thr)
        form2.addRow('模板阈值', row3)

        row4 = QHBoxLayout()
        self.sl_fuzzy = QSlider(Qt.Horizontal)
        self.sl_fuzzy.setRange(60, 98)
        self.sl_fuzzy.setToolTip('识别结果与关键字的相似度门槛。\n'
                                 '越低越容易命中，也越容易误报；0.82 大约能容忍认错一个字。')
        self.sl_fuzzy.valueChanged.connect(self._update_fuzzy)
        self.lbl_fuzzy = QLabel('0.82')
        row4.addWidget(self.sl_fuzzy, 1)
        row4.addWidget(self.lbl_fuzzy)
        form2.addRow('OCR 容错', row4)
        self._form_thr = form2
        lay.addLayout(form2)
        lay.addStretch(1)

        self._wire(self.g_text, [self.cmb_mode, self.stack, self.sl_thr, self.sl_fuzzy])
        return w

    def _page_ocr(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        form = QFormLayout()
        self.ed_keyword = QLineEdit()
        self.ed_keyword.setPlaceholderText('要监测的关键字，多个用 | 分隔，例如：事故总|跳闸')
        form.addRow('关键字', self.ed_keyword)
        self.lbl_ocr = QLabel()
        self.lbl_ocr.setWordWrap(True)
        form.addRow('识别引擎', self.lbl_ocr)
        lay.addLayout(form)
        lay.addWidget(_hint('拍屏摩尔纹会影响识别率：关键字取 3 个字以上、字形差异大的词。'))
        return w

    def _page_tpl(self):
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        row = QHBoxLayout()
        self.ed_tpl = QLineEdit()
        self.ed_tpl.setReadOnly(True)
        self.ed_tpl.setPlaceholderText('尚未取模板')
        self.btn_take = QPushButton('取当前区域为模板')
        self.btn_take.clicked.connect(self._take_template)
        row.addWidget(self.ed_tpl, 1)
        row.addWidget(self.btn_take)
        lay.addLayout(row)
        self.lbl_tpl = QLabel('模板预览')
        self.lbl_tpl.setAlignment(Qt.AlignCenter)
        self.lbl_tpl.setMinimumHeight(64)
        self.lbl_tpl.setStyleSheet('background:#FAFBFC;border:1px dashed #E5E7EB;'
                                   'border-radius:6px;color:#8A8F98;')
        lay.addWidget(self.lbl_tpl)
        lay.addWidget(_hint('在"目标文字出现"的那一刻取模板最准；换分辨率会自动缩放比对。'))
        return w

    # ------------------------------------------------------------------
    def _wire(self, box, widgets):
        """分组取消勾选时把内部控件置灰，避免"没勾选却改参数"的困惑。"""
        def _apply(on):
            for w in widgets:
                w.setEnabled(bool(on))
        box.toggled.connect(_apply)
        _apply(box.isChecked())
        return _apply

    def _fit_stack(self, stack):
        """把 QStackedWidget 的高度锁到"当前这一页"。

        QStackedWidget 的 sizeHint 取的是所有子页里最高的那个：比如"按颜色判别"
        只有两行，却因为"参考图比对"那页更高，中间空出一大块。换页时重新锁一次，
        参数就贴着上一行排，页与页之间不再跳空。
        """
        page = stack.currentWidget()
        if page is None:
            return
        h = max(48, int(page.sizeHint().height()))
        stack.setMinimumHeight(h)
        stack.setMaximumHeight(h)

    def _on_mode_changed(self, _idx):
        is_ocr = self.cmb_mode.currentData() == 'ocr'
        self.stack.setCurrentIndex(0 if is_ocr else 1)
        self._fit_stack(self.stack)
        QTimer.singleShot(0, self._apply_size)
        # 模板模式用"模板阈值"，OCR 模式用"OCR 容错"，另一个藏起来免得误导
        try:
            self._form_thr.setRowVisible(0, not is_ocr)
            self._form_thr.setRowVisible(1, is_ocr)
        except Exception:
            self.sl_thr.setEnabled(not is_ocr)
            self.sl_fuzzy.setEnabled(is_ocr)

    def _update_thr(self, val):
        self.lbl_thr.setText('%.2f' % (val / 100.0))

    def _update_fuzzy(self, val):
        self.lbl_fuzzy.setText('%.2f' % (val / 100.0))

    # ---------------------- 状态判据：参考图比对 ----------------------
    def _on_state_mode_changed(self, _idx):
        mode = self.cmb_state_mode.currentData() or 'appear'
        self.stack_state.setCurrentIndex({'appear': 0, 'color': 1, 'ref': 2}.get(mode, 0))
        # "按色块目标判断"只对颜色判别那一页有意义：外观基线自己就在找目标，
        # 参考图比对是整幅比像素，都用不上这个开关。
        is_color = (mode == 'color')
        self.ck_blob.setVisible(is_color)
        self.lbl_blob.setVisible(is_color)
        self._fit_stack(self.stack_state)
        QTimer.singleShot(0, self._apply_size)

    def _update_appear_thr(self, val):
        self.lbl_appear_thr.setText('%.2f' % (val / 100.0))

    def _sync_base_preview(self):
        """把基线图和摘要摊在页面上：学了没有、学的是什么样，一眼能看到。"""
        c = self._state_cfg()
        base = c.get('base')
        img_path = (c.get('base_img') or '').strip()
        img = refcmp.load_image(img_path) if (img_path and os.path.exists(img_path)) else None
        if img is not None:
            pm = _np_to_pixmap(img, 150)
            if pm is not None:
                self.lbl_base.setPixmap(pm)
                self.lbl_base.setText('')
        else:
            self.lbl_base.setPixmap(QPixmap())
            self.lbl_base.setText('基线预览')
        if base:
            self.lbl_base_info.setText('已学正常外观：%s' % appearance.describe(base))
            self.lbl_base_info.setStyleSheet('color:#1B6E3C;')
        else:
            self.lbl_base_info.setText(
                '还没学正常外观。这块区域的状态判据会显示"未配置"并按警告提示一次；'
                '请在压板处于正常状态时点"取当前画面为正常"。')
            self.lbl_base_info.setStyleSheet('color:#8A5A00;')

    def _take_base(self):
        """学一次正常外观。存两样东西：指纹（判定用）与截图（人工核对用）。"""
        roi = self._roi_now()
        if roi is None or roi.size == 0:
            QMessageBox.information(self, '没有画面',
                                    '请先开始采集（或载入回放），并让压板处于"正常状态"，'
                                    '再点这个按钮。')
            return
        fp = appearance.fingerprint(roi)
        if fp is None:
            QMessageBox.warning(self, '读不出画面', '这块区域太小或格式异常，请重新框选。')
            return
        if not fp.get('has'):
            QMessageBox.warning(
                self, '没找到指示物',
                '这块区域里看不出明显的压板指示物（色块 / 圆点 / 指示灯）。\n\n'
                '请把区域框到指示物上。连旁边的状态文字一起框上没问题，'
                '但别只框背景——背景学下来之后，任何画面变化都会被当成"状态变了"。')
            return
        if not os.path.isdir(TPLDIR):
            os.makedirs(TPLDIR)
        dst = os.path.join(TPLDIR, 'base_%s_%s.png'
                           % (self.task.get('id', 't'), _now_tag()))
        ok, buf = cv2.imencode('.png', roi)
        if not ok:
            QMessageBox.warning(self, '保存失败', '图像编码失败，请重试。')
            return
        try:
            buf.tofile(dst)
        except Exception as exc:
            QMessageBox.warning(self, '保存失败',
                                '基线图写入失败：%s\n请检查目录权限或磁盘空间。' % exc)
            return
        c = self._state_cfg()
        c['base'] = fp
        c['base_img'] = dst
        self._sync_base_preview()

    def _clear_base(self):
        c = self._state_cfg()
        c['base'] = None
        c['base_img'] = ''
        self._sync_base_preview()

    def _update_ref_thr(self, val):
        self.lbl_ref_thr.setText('%.2f' % (val / 100.0))
        # 外观页那个滑条和这里共用 ref_threshold，必须一起动
        if getattr(self, 'sl_aref', None) is not None:
            self.sl_aref.blockSignals(True)
            self.sl_aref.setValue(val)
            self.sl_aref.blockSignals(False)
            self.lbl_aref_thr.setText('%.2f' % (val / 100.0))

    def _state_cfg(self):
        c = self.task.setdefault('checks', default_checks()).setdefault(
            KIND_STATE, dict(default_checks()[KIND_STATE]))
        return c

    def _upload_ref(self, use_ref=None):
        path, _f = QFileDialog.getOpenFileName(
            self, '选择一张"正确状态"的截图', '',
            '图片 (*.png *.jpg *.jpeg *.bmp);;所有文件 (*.*)')
        if not path:
            return
        img = refcmp.load_image(path)
        if img is None:
            QMessageBox.warning(self, '读不出这张图',
                                '文件可能不是图片，或者已损坏。\n请换一张 png / jpg 再试。')
            return

        # 最常见的误用：直接把整屏截图丢进来，而区域只是屏幕上的一小块。
        # 那样长宽比对不上，比对结果没有意义，务必先拦一下。
        roi = self._roi_now()
        if roi is not None and roi.size > 0:
            ih, iw = img.shape[:2]
            rh, rw = roi.shape[:2]
            if rw > 0 and rh > 0:
                ar_img = float(iw) / max(1, ih)
                ar_roi = float(rw) / max(1, rh)
                ratio = max(ar_img, ar_roi) / max(1e-6, min(ar_img, ar_roi))
                if ratio > 1.25:
                    ret = QMessageBox.question(
                        self, '这张图的比例不对',
                        '图片是 %d × %d，当前区域是 %d × %d，长宽比相差 %.0f%%。\n\n'
                        '多半是把整屏截图直接选进来了。正确的做法是：截图后**只裁出'
                        '这块区域**再上传；也可以直接点"取当前画面为参考图"。\n\n'
                        '仍要使用这张图吗？（会强行拉伸比对，容易误判）'
                        % (iw, ih, rw, rh, (ratio - 1.0) * 100),
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                    if ret != QMessageBox.Yes:
                        return

        if not os.path.isdir(TPLDIR):
            os.makedirs(TPLDIR)
        # 统一转存 png：jpg 的块状压缩噪声会把"正常"的基线差异抬高，
        # 且反复压缩会让同画面也判"偏离"
        dst = os.path.join(TPLDIR, 'state_%s_%s.png'
                           % (self.task.get('id', 't'), _now_tag()))
        if not refcmp.save_ref(img, dst):
            QMessageBox.warning(self, '保存失败', '参考图写入失败，请检查目录权限或磁盘空间。')
            return
        self._state_cfg()['ref'] = dst
        self._sync_ref_preview()
        self.lbl_ref_test.setText('已保存参考图，可点右侧"立即比对当前画面"验证')
        self.lbl_ref_test.setStyleSheet('color:#1B6E3C;')
        if use_ref:
            # 在外观页上传的：顺手把"同时比对图片"勾上，省一步
            self.ck_use_ref.setChecked(True)

    def _take_ref(self, use_ref=None):
        roi = self._roi_now()
        if roi is None or roi.size == 0:
            QMessageBox.information(self, '没有画面',
                                    '请先开始采集（或载入回放），并让画面处于"正确状态"，'
                                    '再点这个按钮。')
            return
        if not os.path.isdir(TPLDIR):
            os.makedirs(TPLDIR)
        dst = os.path.join(TPLDIR, 'state_%s_%s.png'
                           % (self.task.get('id', 't'), _now_tag()))
        if not refcmp.save_ref(roi, dst):
            QMessageBox.warning(self, '保存失败', '参考图写入失败，请检查目录权限或磁盘空间。')
            return
        self._state_cfg()['ref'] = dst
        self._sync_ref_preview()
        self.lbl_ref_test.setText('已把当前画面存为参考图（%d × %d）'
                                  % (roi.shape[1], roi.shape[0]))
        self.lbl_ref_test.setStyleSheet('color:#1B6E3C;')
        if use_ref:
            self.ck_use_ref.setChecked(True)

    def _clear_ref(self):
        c = self._state_cfg()
        old = c.get('ref') or ''
        c['ref'] = ''
        self._sync_ref_preview()
        self.lbl_ref_test.setText('已清除参考图引用（磁盘上的文件保留在 templates 目录）')
        self.lbl_ref_test.setStyleSheet('color:#8A8F98;')
        if old:
            self.ed_ref.setText('')

    def _sync_ref_preview(self):
        path = (self._state_cfg().get('ref') or '').strip()
        self.ed_ref.setText(path)
        self.ed_ref.setCursorPosition(0)
        # 外观页那行只读路径跟着走，两页看到的是同一份配置
        if getattr(self, 'ed_aref', None) is not None:
            self.ed_aref.setText(path)
            self.ed_aref.setCursorPosition(0)
        img = refcmp.load_image(path) if path else None
        if img is None:
            self.lbl_ref.setPixmap(QPixmap())
            self.lbl_ref.setFixedHeight(72)
            self.lbl_ref.setText('参考图预览（尚未上传）' if not path
                                 else '参考图读不出来：%s' % os.path.basename(path))
            return
        pm = _np_to_pixmap(img, 300)
        if pm is not None and pm.height() > 180:
            # 预览区固定最高 180：不限制的话 1:1 长宽比会把弹窗撑到屏幕外，
            # 而 QVBoxLayout 又会把 QLabel 压回去，结果是图片上沿被裁掉一截
            pm = pm.scaledToHeight(180, Qt.SmoothTransformation)
        if pm is not None:
            self.lbl_ref.setPixmap(pm)
            self.lbl_ref.setText('')
            self.lbl_ref.setFixedHeight(max(72, pm.height() + 8))
            self.lbl_ref.setToolTip('%s\n%d × %d' % (path, img.shape[1], img.shape[0]))

    def _test_ref(self):
        """立即拿当前画面和参考图比一次，把三项差异摊开——比等采样周期快得多。"""
        path = (self._state_cfg().get('ref') or '').strip()
        if not path:
            self.lbl_ref_test.setText('还没有参考图')
            self.lbl_ref_test.setStyleSheet('color:#A32D2D;')
            return
        ref = refcmp.load_image(path)
        if ref is None:
            self.lbl_ref_test.setText('参考图读不出来：%s' % path)
            self.lbl_ref_test.setStyleSheet('color:#A32D2D;')
            return
        roi = self._roi_now()
        if roi is None or roi.size == 0:
            self.lbl_ref_test.setText('没有画面：先开始采集或载入回放')
            self.lbl_ref_test.setStyleSheet('color:#A32D2D;')
            return
        r = refcmp.compare(roi, ref)
        if r is None:
            self.lbl_ref_test.setText('比对失败（区域或参考图尺寸异常）')
            self.lbl_ref_test.setStyleSheet('color:#A32D2D;')
            return
        thr = self.sl_ref.value() / 100.0
        ok = r['diff'] <= thr
        txt = ('差异 %.3f → 与参考图%s（阈值 %.2f）\n'
               '色度 %.3f ｜ 绿红 %.3f ｜ 结构 %s%s'
               % (r['diff'], '一致' if ok else '不一致', thr,
                  r['chroma'], r['gr'],
                  ('%.3f' % r['struct']) if r['struct_ok'] else '不参与（纯色区）',
                  ''))
        if r['shift'] != (0, 0):
            txt += '　已校正偏移 %+d,%+d px' % r['shift']
        if not ok:
            txt += '\n若此刻其实是正确状态，请重新上传参考图，或把"允许差异"调大'
        self.lbl_ref_test.setText(txt)
        self.lbl_ref_test.setStyleSheet('color:%s;' % ('#1B6E3C' if ok else '#A32D2D'))

    def _roi_now(self):
        if self.frame_provider is None:
            return None
        frame = self.frame_provider()
        if frame is None:
            return None
        return roi_mod.crop(frame, self.task.get('rect') or [0, 0, 0.2, 0.2])

    def _take_template(self):
        roi = self._roi_now()
        if roi is None or roi.size == 0:
            QMessageBox.information(self, '没有画面', '请先开始采集或载入回放画面，再取模板。')
            return
        if not os.path.isdir(TPLDIR):
            os.makedirs(TPLDIR)
        name = '%s_%s.png' % (self.task.get('id', 'tpl'), _now_tag())
        path = os.path.join(TPLDIR, name)
        ok, buf = cv2.imencode('.png', roi)
        if not ok:
            QMessageBox.warning(self, '保存失败', '图像编码失败，请重试。')
            return
        buf.tofile(path)
        self.task['checks'][KIND_TEXT]['template'] = path
        self.ed_tpl.setText(path)
        self.ed_tpl.setCursorPosition(0)
        pm = _np_to_pixmap(roi)
        if pm is not None:
            self.lbl_tpl.setPixmap(pm)
        self.lbl_tpl.setText('')
        QMessageBox.information(self, '模板已保存',
                                '已把当前这块区域存为模板。\n'
                                '注意：模板来自当前画面，请确认取模板时目标文字确实已出现。')

    def _capture_color(self, label):
        roi = self._roi_now()
        if roi is None or roi.size == 0:
            QMessageBox.information(self, '没有画面', '请先开始采集或载入回放画面。')
            return
        rgb = dominant_color(roi)
        if rgb is None:
            QMessageBox.warning(self, '取色失败',
                                '这块区域里没找到明显的绿色或红色。请把区域框到压板色块上。')
            return
        c = self.task['checks'][KIND_STATE]
        c.setdefault('colors', {})[label] = rgb
        self._sync_swatches()
        QMessageBox.information(self, '已记录', '已记录"当前画面"为 %s 颜色。' % label)

    def _sync_swatches(self):
        colors = self.task['checks'][KIND_STATE].get('colors') or {}
        for label, lab in (('投入', self.sw_in), ('退出', self.sw_out)):
            rgb = colors.get(label)
            if not rgb:
                lab.setText('%s色：未记录' % label)
                lab.setStyleSheet('color:#8A8F98;')
                continue
            lab.setText('%s色：RGB(%d,%d,%d)' % (label, rgb[0], rgb[1], rgb[2]))
            lab.setStyleSheet('border:1px solid #E5E7EB;border-radius:6px;padding:4px 8px;'
                              'background:rgb(%d,%d,%d);color:%s;'
                              % (rgb[0], rgb[1], rgb[2],
                                 '#FFFFFF' if sum(rgb) < 420 else '#1F2430'))

    # ------------------------------------------------------------------
    def _load(self):
        t = self.task
        self.ed_name.setText(t.get('name') or '')
        self.ck_enabled.setChecked(bool(t.get('enabled', True)))
        self.sp_cool.setValue(int(t.get('cooldown',
                                        (self.cfg.get('notify') or {}).get('cooldown', 300))))
        rect = t.get('rect') or [0, 0, 0, 0]
        canvas = self.cfg.get('canvas') or {}
        cw, ch = int(canvas.get('w', 1920)), int(canvas.get('h', 1080))
        self.ed_size.setText('x=%.1f%%  y=%.1f%%  %.1f%% × %.1f%%　（约 %d × %d 像素）'
                             % (rect[0] * 100, rect[1] * 100, rect[2] * 100, rect[3] * 100,
                                int(rect[2] * cw), int(rect[3] * ch)))

        # 采样时间先落值：它会触发 _sync_limits 把各判据 D 的下限抬到位，
        # 之后再写 D 的值，就不会出现"填 121 被夹成 180 又自己跳回来"的错觉。
        self.sp_task_ts.setValue(int(round(float(
            t.get('T_s') or (self.cfg.get('timing') or {}).get('T_s') or 10))))

        f = t['checks'][KIND_FREEZE]
        self.g_freeze.setChecked(bool(f.get('on')))
        self.sp_d.setValue(int(f.get('D', FREEZE_MIN_D)))
        self.ck_freeze_text.setChecked(bool(f.get('ocr_text', True)))
        self.sp_freeze_every.setValue(int(f.get('every', 0) or 0))

        s = t['checks'][KIND_STATE]
        self.g_state.setChecked(bool(s.get('on')))
        self.cmb_expect.setCurrentIndex(0 if s.get('expect', '投入') == '投入' else 1)
        self.ck_blob.setChecked(bool(s.get('use_blob', True)))
        self.sp_gs_d.setValue(int(s.get('D', 30)))
        smode = self.cmb_state_mode.findData(s.get('mode', 'appear'))
        self.cmb_state_mode.setCurrentIndex(max(0, smode))
        self.sl_ref.setValue(max(2, min(80, int(round(
            float(s.get('ref_threshold', 0.25)) * 100)))))
        self.lbl_ref_thr.setText('%.2f' % (self.sl_ref.value() / 100.0))
        self.sl_appear.setValue(max(5, min(90, int(round(
            float(s.get('appear_threshold', 0.35)) * 100)))))
        self.lbl_appear_thr.setText('%.2f' % (self.sl_appear.value() / 100.0))
        kw = (s.get('hint_keyword') or '').strip()
        self.ck_hint.setChecked(bool(kw))
        self.ed_hint.setText(kw)
        self.ed_hint.setEnabled(bool(kw))
        self.ck_use_ref.setChecked(bool(s.get('use_ref', False)))
        self.w_aref.setVisible(self.ck_use_ref.isChecked())
        self._sync_ref_preview()
        self._sync_base_preview()
        self._on_state_mode_changed(self.cmb_state_mode.currentIndex())

        # 配置里被自动修正过的痕迹（normalize_timing 写的 note）在这里摊开
        self._notes = [x for x in (t.get('T_s_note'), t.get('cooldown_note')) if x]
        self.lbl_freeze_note.setText(f.get('D_note') or '')
        self.lbl_freeze_note.setVisible(bool(f.get('D_note')))
        self._sync_limits()

        x = t['checks'][KIND_TEXT]
        self.g_text.setChecked(bool(x.get('on')))
        midx = self.cmb_mode.findData(x.get('mode', 'ocr'))
        self.cmb_mode.setCurrentIndex(max(0, midx))
        self.ed_tpl.setText(x.get('template', ''))
        self.ed_tpl.setCursorPosition(0)
        self.ed_keyword.setText(x.get('keyword', ''))
        self.sl_thr.setValue(max(50, min(99, int(round(float(x.get('threshold', 0.80)) * 100)))))
        self.lbl_thr.setText('%.2f' % (self.sl_thr.value() / 100.0))
        self.sl_fuzzy.setValue(max(60, min(98, int(round(float(x.get('fuzzy', 0.82)) * 100)))))
        self.lbl_fuzzy.setText('%.2f' % (self.sl_fuzzy.value() / 100.0))

        st = ocr_mod.status()
        if st['available']:
            self.lbl_ocr.setText(st.get('note') or st['label'])
            self.lbl_ocr.setToolTip('%s\n%s' % (st['label'], st.get('note', '')))
            self.lbl_ocr.setStyleSheet('color:#1B6E3C;')
        else:
            self.lbl_ocr.setText('不可用：%s' % st.get('note', ''))
            self.lbl_ocr.setToolTip('文字判据会自动降级为"未配置"，不影响其它判据')
            self.lbl_ocr.setStyleSheet('color:#A32D2D;')

        self._sync_swatches()
        tpl = x.get('template', '')
        if tpl and os.path.exists(tpl):
            img = cv2.imdecode(np.fromfile(tpl, dtype=np.uint8), cv2.IMREAD_COLOR)
            pm = _np_to_pixmap(img)
            if pm is not None:
                self.lbl_tpl.setPixmap(pm)
                self.lbl_tpl.setText('')
        self._on_mode_changed(self.cmb_mode.currentIndex())

    # ------------------------------------------------------------------
    def _collect(self):
        t = self.task
        name = self.ed_name.text().strip()
        t['name'] = name or t.get('name') or t.get('id') or '区域'
        t['enabled'] = self.ck_enabled.isChecked()
        t['cooldown'] = self.sp_cool.value()
        # 采样时间属于任务：这里写进去，config.normalize_timing 保存时再按
        # "2~600 秒 / 60 的整数倍挪开 1 秒"收敛一次。
        t['T_s'] = float(self.sp_task_ts.value())
        c = t.setdefault('checks', default_checks())

        c[KIND_FREEZE].update({'on': self.g_freeze.isChecked(),
                               'D': int(self.sp_d.value()),
                               'ocr_text': self.ck_freeze_text.isChecked(),
                               'every': int(self.sp_freeze_every.value())})
        c[KIND_STATE].update({'on': self.g_state.isChecked(),
                              'mode': self.cmb_state_mode.currentData() or 'appear',
                              'expect': self.cmb_expect.currentText(),
                              'use_blob': self.ck_blob.isChecked(),
                              'D': int(self.sp_gs_d.value()),
                              'ref': self.ed_ref.text().strip(),
                              'ref_threshold': round(self.sl_ref.value() / 100.0, 2),
                              'appear_threshold': round(self.sl_appear.value() / 100.0, 2),
                              # 第三通道：外观页里勾了才生效
                              'use_ref': bool(self.ck_use_ref.isChecked()),
                              # 没勾"同时核对状态文字"就等于没配关键字：
                              # 留着一个不生效的词，下次打开会以为它在起作用。
                              'hint_keyword': (self.ed_hint.text().strip()
                                               if self.ck_hint.isChecked() else '')})
        c[KIND_TEXT].update({'on': self.g_text.isChecked(),
                             'mode': self.cmb_mode.currentData(),
                             'template': self.ed_tpl.text().strip(),
                             'keyword': self.ed_keyword.text().strip(),
                             'threshold': round(self.sl_thr.value() / 100.0, 2),
                             'fuzzy': round(self.sl_fuzzy.value() / 100.0, 2)})
        # 旧的 debounce / D_note 留着会让 normalize_timing 误以为"用户手动改过"，
        # 也会让下一次迁移又按旧口径换算一遍，直接清掉。
        for kind in CHECK_ORDER:
            (c.get(kind) or {}).pop('debounce', None)
            (c.get(kind) or {}).pop('D_note', None)
        t.pop('T_s_note', None)
        t.pop('cooldown_note', None)
        return t

    def _check(self):
        t = self._collect()
        kinds = checks_on(t)
        if not kinds:
            self.lbl_warn.setText('还没有勾选任何监测项（卡死 / 状态 / 文字），'
                                  '这块区域不会参与判定。')
            self.lbl_warn.setVisible(True)
            self.tabs.setCurrentIndex(0)     # 回到"基本"页，一眼看到汇总
            return False
        self.lbl_warn.setVisible(False)
        return True

    def accept(self):
        if not self._check():
            return
        c = self.task['checks'][KIND_STATE]
        if c.get('on') and c.get('mode') == 'appear' and not c.get('base'):
            # 同参考图：不阻止保存，但要说清后果，否则上线后以为在盯，其实一直"未配置"
            QMessageBox.information(
                self, '还没学"正常外观"',
                '这块区域选了"按外观变化判别"，但还没学正常外观。\n\n'
                '保存后它可以参与监测，但状态那一项会显示"未配置"，并按警告提示一次，'
                '直到你点"取当前画面为正常"或改回按颜色判别。\n\n'
                '建议现在就在压板处于期望状态时点一下那个按钮。')
        if c.get('on') and c.get('mode') == 'ref' and not (c.get('ref') or '').strip():
            # 不阻止保存：用户可能想先把区域配好、等画面正常了再补参考图。
            # 但必须说清楚后果，否则上线后会以为"状态判据在工作"，其实一直是"未配置"。
            QMessageBox.information(
                self, '还没上传参考图',
                '这块区域选了"与正确状态图片比对"，但还没有参考图。\n\n'
                '保存后它可以正常参与监测，但状态那一项会显示"未配置"，并按警告提示一次，'
                '直到你上传图片或改回按颜色判别。\n\n'
                '建议现在就点"取当前画面为参考图"（画面处于正确状态时）或"上传图片…"。')
        if c.get('on') and c.get('mode') == 'appear' and c.get('use_ref') \
                and not (c.get('ref') or '').strip():
            QMessageBox.information(
                self, '开了图片比对，但还没有图片',
                '这块区域勾了"同时与正确状态图片比对"，但还没有图。\n\n'
                '保存后状态那一项会显示"未配置"，并按警告提示一次——因为这一路'
                '本该参与的判定缺席了，不能假装正常。\n\n'
                '建议现在就点"取当前画面为图"（画面处于正确状态时），或取消勾选。')
        super(TaskDialog, self).accept()

    def result_task(self):
        return self._collect()


def _now_tag():
    import time
    return time.strftime('%Y%m%d_%H%M%S')
