# -*- coding: utf-8 -*-
"""单个任务的配置弹窗：分页填参数，每个判据一页。

V3 起几个判据用"可勾选"呈现——勾上才参与判定。
V10 起改成选项卡：一页一件事（基本 / 卡死 / 状态 / 文字 / 指令），
没勾的判据只有一行开关，点进哪页才展开哪页的参数；
长说明一律收进 tooltip，页面上只留一句短提示。
"""

import copy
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

from ..config import (CHECK_ORDER, KIND_FREEZE, KIND_STATE, KIND_STAMP,
                      KIND_TEXT, KIND_NAMES, checks_on, default_checks)
from ..vision import ocr as ocr_mod
from ..vision import refcmp
from ..vision import roi as roi_mod
from ..vision.stamp import FIELDS, FIELD_LABELS
from ..vision.state import dominant_color

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TPLDIR = os.path.join(ROOT, 'templates')


def _hint(text):
    lab = QLabel(text)
    lab.setObjectName('hint')
    lab.setWordWrap(True)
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
        # 改一个数要上下翻半天；现在按"基本 / 卡死 / 状态 / 文字 / 指令"分页，
        # 没勾的判据只有一行开关，点进哪页才展开哪页的参数。
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.addTab(self._page_basic(), '基本')
        self.tabs.addTab(self._group_freeze(), '数据卡死')
        self.tabs.addTab(self._group_state(), '状态变化')
        self.tabs.addTab(self._group_text(), '特定文字')
        self.tabs.addTab(self._group_stamp(), '指令时间')
        root.addWidget(self.tabs, 1)

        # 判据勾选状态直接标在页签上（●=已启用），不用逐页点开确认
        self._tab_checks = [(1, self.g_freeze, '数据卡死'),
                            (2, self.g_state, '状态变化'),
                            (3, self.g_text, '特定文字'),
                            (4, self.g_stamp, '指令时间')]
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
        self.sp_cool = QSpinBox()
        self.sp_cool.setRange(10, 3600)
        self.sp_cool.setSingleStep(30)
        self.sp_cool.setSuffix(' 秒')
        self.sp_cool.setToolTip('这条异常还在持续时，隔多久再弹一次窗、再记一条日志。\n'
                                '异常出现的那一刻立刻报警，不受它影响；\n'
                                '异常消失后再出现也会立刻报警。')
        form.addRow('下一次报警间隔', self.sp_cool)
        lay.addLayout(form)

        lay.addWidget(_hint('默认取"全局设置 → 通知"里的值，这里可以给这个区域单独调。'))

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
        self.sp_d.setRange(30, 600)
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
        self.cmb_state_mode.addItem('按颜色判别（绿＝投入，红＝退出）', 'color')
        self.cmb_state_mode.addItem('与"正确状态"图片比对（推荐用于非绿红目标）', 'ref')
        self.cmb_state_mode.currentIndexChanged.connect(self._on_state_mode_changed)
        form.addRow('判定方式', self.cmb_state_mode)
        self.sp_debounce = QSpinBox()
        self.sp_debounce.setRange(1, 10)
        self.sp_debounce.setSuffix(' 个采样周期')
        self.sp_debounce.setToolTip('连续这么多个采样周期一致才认账，防单帧闪烁')
        form.addRow('去抖', self.sp_debounce)
        lay.addLayout(form)

        self.stack_state = QStackedWidget()
        self.stack_state.addWidget(self._page_state_color())
        self.stack_state.addWidget(self._page_state_ref())
        lay.addWidget(self.stack_state)
        lay.addWidget(_hint('判不准时不会沉默：界面显示"不确定"或"未配置"，'
                            '并按警告提示一次。'))
        lay.addStretch(1)
        self._wire(self.g_state, [self.cmb_state_mode, self.sp_debounce,
                                  self.stack_state])
        return w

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

    def _group_stamp(self):
        """指令时间判据：OCR 抽出画面上的"值"，比对它有没有变。

        与「数据卡死」的区别在判定依据：
            卡死  看的是像素有没有动——画面上任何变化都会刷新计时
            指令  看的是业务值有没有变——别的列刷新、鼠标移动都不影响结论
        现场"调度指令一分钟一条"，指令下发时间这一列停住不动，
        就是最直接的"指令进不来"的证据。
        """
        w, lay = self._page_lay()
        self.g_stamp = self._group('指令时间', KIND_STAMP)
        lay.addWidget(self.g_stamp)

        form = QFormLayout()
        form.setSpacing(8)

        self.cmb_stamp_field = QComboBox()
        for f in FIELDS:
            self.cmb_stamp_field.addItem(FIELD_LABELS.get(f, f), f)
        self.cmb_stamp_field.currentIndexChanged.connect(self._on_stamp_field_changed)
        form.addRow('取什么值', self.cmb_stamp_field)

        self.ed_stamp_pattern = QLineEdit()
        self.ed_stamp_pattern.setPlaceholderText('自定义正则，例如 \\d{4}-\\d{2}-\\d{2}')
        form.addRow('正则表达式', self.ed_stamp_pattern)

        self.sp_stamp_d = QSpinBox()
        self.sp_stamp_d.setRange(30, 600)
        self.sp_stamp_d.setSingleStep(10)
        self.sp_stamp_d.setSuffix(' 秒')
        self.sp_stamp_d.setToolTip('这个值连续多久没有变化，就判定为指令未下发')
        form.addRow('判定时长 D', self.sp_stamp_d)

        self.sp_stamp_samples = QSpinBox()
        self.sp_stamp_samples.setRange(1, 10)
        self.sp_stamp_samples.setSuffix(' 次采样')
        self.sp_stamp_samples.setToolTip('连续几次采样读到同一个新值，才确认"状态真的变了"。\n'
                                         '调大更抗 OCR 抖动；调小更灵敏。默认 2 次。')
        form.addRow('对比采样次数', self.sp_stamp_samples)

        self.sp_stamp_tol = QSpinBox()
        self.sp_stamp_tol.setRange(0, 3)
        self.sp_stamp_tol.setSuffix(' 个字符')
        self.sp_stamp_tol.setToolTip('归一化之后，允许错几个字符仍算"同一个值"。\n'
                                     '默认 0 = 精确比较。\n'
                                     '取"时刻"时这一项不生效（会置灰）：钟表每秒钟都在走，'
                                     '"15:03:22 变成 15:03:23" 只差一个字符，\n'
                                     '允许错 1 位就会把这一格之差当成没变，'
                                     '活着的画面反倒被判成指令未下发。\n'
                                     '认字的问题由程序在抽值时解决（多路投票 + 量程修复）。')
        form.addRow('字符容错', self.sp_stamp_tol)

        self.sp_stamp_every = QSpinBox()
        self.sp_stamp_every.setRange(0, 600)
        self.sp_stamp_every.setSingleStep(5)
        self.sp_stamp_every.setSpecialValueText('跟随采样周期')
        self.sp_stamp_every.setSuffix(' 秒')
        self.sp_stamp_every.setToolTip('这个判据多久检查一次（OCR 单次 60~330 毫秒）。\n'
                                       '0 = 跟随全局采样周期 T_s。')
        form.addRow('检测间隔', self.sp_stamp_every)

        lay.addLayout(form)
        lay.addWidget(_hint('框住随调度指令变化的值（指令列表的下发时间列、或某路遥测数值）：'
                            '值在变就正常，停住不动就报警。'))
        lay.addStretch(1)

        self._wire(self.g_stamp, [self.cmb_stamp_field, self.ed_stamp_pattern,
                                  self.sp_stamp_d, self.sp_stamp_samples,
                                  self.sp_stamp_tol, self.sp_stamp_every])
        return w

    def _on_stamp_field_changed(self, _idx):
        """只有选了"自定义正则"才让正则输入框可编辑。

        取"时刻"时把字符容错置灰：钟表每秒钟都在走，
        允许错一位就会把"15:03:22 变成 15:03:23"当成没变，
        活着的画面反倒会被误判成指令未下发。
        """
        field = self.cmb_stamp_field.currentData()
        is_custom = field == 'custom'
        self.ed_stamp_pattern.setEnabled(is_custom)
        self.sp_stamp_tol.setEnabled(field != 'time')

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
        is_ref = self.cmb_state_mode.currentData() == 'ref'
        self.stack_state.setCurrentIndex(1 if is_ref else 0)
        self._fit_stack(self.stack_state)
        QTimer.singleShot(0, self._apply_size)

    def _update_ref_thr(self, val):
        self.lbl_ref_thr.setText('%.2f' % (val / 100.0))

    def _state_cfg(self):
        c = self.task.setdefault('checks', default_checks()).setdefault(
            KIND_STATE, dict(default_checks()[KIND_STATE]))
        return c

    def _upload_ref(self):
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

    def _take_ref(self):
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

        f = t['checks'][KIND_FREEZE]
        self.g_freeze.setChecked(bool(f.get('on')))
        self.sp_d.setValue(int(f.get('D', (self.cfg.get('timing') or {}).get('D_default', 120))))
        self.ck_freeze_text.setChecked(bool(f.get('ocr_text', True)))
        self.sp_freeze_every.setValue(int(f.get('every', 0) or 0))

        s = t['checks'][KIND_STATE]
        self.g_state.setChecked(bool(s.get('on')))
        self.cmb_expect.setCurrentIndex(0 if s.get('expect', '投入') == '投入' else 1)
        self.sp_debounce.setValue(int(s.get('debounce', 2)))
        smode = self.cmb_state_mode.findData(s.get('mode', 'color'))
        self.cmb_state_mode.setCurrentIndex(max(0, smode))
        self.sl_ref.setValue(max(2, min(80, int(round(
            float(s.get('ref_threshold', 0.25)) * 100)))))
        self.lbl_ref_thr.setText('%.2f' % (self.sl_ref.value() / 100.0))
        self._sync_ref_preview()
        self._on_state_mode_changed(self.cmb_state_mode.currentIndex())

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

        st = t['checks'][KIND_STAMP]
        self.g_stamp.setChecked(bool(st.get('on')))
        sidx = self.cmb_stamp_field.findData(st.get('field', 'time'))
        self.cmb_stamp_field.setCurrentIndex(max(0, sidx))
        self.ed_stamp_pattern.setText(st.get('pattern', ''))
        self.sp_stamp_d.setValue(int(st.get('D', (self.cfg.get('timing') or {}).get('D_default', 120))))
        self.sp_stamp_samples.setValue(int(st.get('samples', 2)))
        self.sp_stamp_tol.setValue(int(st.get('tolerance', 0) or 0))
        self.sp_stamp_every.setValue(int(st.get('every', 0) or 0))
        self._on_stamp_field_changed(self.cmb_stamp_field.currentIndex())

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
        c = t.setdefault('checks', default_checks())

        c[KIND_FREEZE].update({'on': self.g_freeze.isChecked(),
                               'D': int(self.sp_d.value()),
                               'ocr_text': self.ck_freeze_text.isChecked(),
                               'every': int(self.sp_freeze_every.value())})
        c[KIND_STATE].update({'on': self.g_state.isChecked(),
                              'mode': self.cmb_state_mode.currentData() or 'color',
                              'expect': self.cmb_expect.currentText(),
                              'debounce': int(self.sp_debounce.value()),
                              'ref': self.ed_ref.text().strip(),
                              'ref_threshold': round(self.sl_ref.value() / 100.0, 2)})
        c[KIND_TEXT].update({'on': self.g_text.isChecked(),
                             'mode': self.cmb_mode.currentData(),
                             'template': self.ed_tpl.text().strip(),
                             'keyword': self.ed_keyword.text().strip(),
                             'threshold': round(self.sl_thr.value() / 100.0, 2),
                             'fuzzy': round(self.sl_fuzzy.value() / 100.0, 2)})
        c[KIND_STAMP].update({'on': self.g_stamp.isChecked(),
                               'field': self.cmb_stamp_field.currentData(),
                               'pattern': self.ed_stamp_pattern.text().strip(),
                               'D': int(self.sp_stamp_d.value()),
                               'samples': int(self.sp_stamp_samples.value()),
                               'tolerance': int(self.sp_stamp_tol.value()),
                               'every': int(self.sp_stamp_every.value())})
        return t

    def _check(self):
        t = self._collect()
        kinds = checks_on(t)
        if not kinds:
            self.lbl_warn.setText('还没有勾选任何监测项（卡死 / 状态 / 文字 / 指令），'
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
        if c.get('on') and c.get('mode') == 'ref' and not (c.get('ref') or '').strip():
            # 不阻止保存：用户可能想先把区域配好、等画面正常了再补参考图。
            # 但必须说清楚后果，否则上线后会以为"状态判据在工作"，其实一直是"未配置"。
            QMessageBox.information(
                self, '还没上传参考图',
                '这块区域选了"与正确状态图片比对"，但还没有参考图。\n\n'
                '保存后它可以正常参与监测，但状态那一项会显示"未配置"，并按警告提示一次，'
                '直到你上传图片或改回按颜色判别。\n\n'
                '建议现在就点"取当前画面为参考图"（画面处于正确状态时）或"上传图片…"。')
        super(TaskDialog, self).accept()

    def result_task(self):
        return self._collect()


def _now_tag():
    import time
    return time.strftime('%Y%m%d_%H%M%S')
