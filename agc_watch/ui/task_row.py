# -*- coding: utf-8 -*-
"""监控区域行：一行一个区域，可改名、可多选判据、可单独启停。

V4 起不再铺三个勾选小标签（横向太占地方，一行吃掉半屏），改成
一个多选下拉框：点开逐项打勾，可同时勾选"卡死 / 状态 / 文字"。
下拉框边框按最坏结果着色——正常灰、无法判断琥珀、异常红；
每一项的详细状态在该下拉框的悬停提示里逐行列出。
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QSizePolicy)

from ..config import CHECK_ORDER, checks_on
from . import CHECK_SHORT, KIND_COLORS, state_style
from .widgets import CheckComboBox

_ROW_H = 34


class TaskRow(QFrame):
    selected = Signal(str)
    renamed = Signal(str, str)
    checkToggled = Signal(str, str, bool)      # tid, kind, on
    toggled = Signal(str, bool)
    configure = Signal(str)
    removed = Signal(str)

    def __init__(self, task, parent=None):
        super(TaskRow, self).__init__(parent)
        self.tid = task.get('id')
        self.setObjectName('taskRow')
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(_ROW_H)
        self._detail_full = '等待采样…'

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 2, 8, 2)
        lay.setSpacing(6)

        self.dot = QLabel()
        self.dot.setFixedSize(9, 9)
        lay.addWidget(self.dot)

        self.edit_name = QLineEdit(task.get('name') or '')
        self.edit_name.setFixedWidth(104)
        self.edit_name.setToolTip('可直接改区域名称，回车生效')
        self.edit_name.editingFinished.connect(self._on_name_edited)
        lay.addWidget(self.edit_name)

        self.checks = dict(task.get('checks') or {})
        self.cmb = CheckComboBox(
            [(k, CHECK_SHORT[k], KIND_COLORS.get(k, '#8A8F98'))
             for k in CHECK_ORDER],
            placeholder='未选判据')
        self.cmb.setFixedWidth(118)
        self.cmb.setToolTip('点开勾选这个区域要看什么，可多选')
        self.cmb.changed.connect(self._on_checks_changed)
        lay.addWidget(self.cmb)
        self.cmb.set_checked_map(self._on_map())

        self.badge = QLabel('初始化')
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setFixedHeight(20)
        self.badge.setMinimumWidth(52)
        self.badge.setStyleSheet('color:#FFFFFF;background:#8A8F98;'
                                 'border-radius:10px;padding:0 8px;')
        lay.addWidget(self.badge)

        # 勾了"文字"就把要看的关键字/模板直接写在行上，不然一行里只显示
        # "文字·未配置"之类的运行态，时间一长没人记得这块到底在等哪几个字。
        self.scope = QLabel('')
        self.scope.setObjectName('scopeTag')
        self.scope.setFixedHeight(20)
        self.scope.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Preferred)
        lay.addWidget(self.scope)

        self.detail = QLabel('等待采样…')
        self.detail.setStyleSheet('color:#6B7280;')
        self.detail.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.detail.setMinimumWidth(0)
        lay.addWidget(self.detail, 1)

        self.btn_cfg = QPushButton('配置')
        self.btn_cfg.setFixedWidth(50)
        self.btn_cfg.setToolTip('打开该区域的详细参数')
        self.btn_cfg.clicked.connect(lambda: self.configure.emit(self.tid))
        lay.addWidget(self.btn_cfg)

        self.btn_run = QPushButton()
        self.btn_run.setFixedWidth(62)
        self.btn_run.clicked.connect(self._on_toggle)
        lay.addWidget(self.btn_run)

        self.btn_del = QPushButton('删除')
        self.btn_del.setObjectName('danger')
        self.btn_del.setFixedWidth(46)
        self.btn_del.clicked.connect(lambda: self.removed.emit(self.tid))
        lay.addWidget(self.btn_del)

        self._enabled = bool(task.get('enabled', True))
        self._sync_toggle()
        self._sync_dot()
        self.sync_scope(task)

    # ------------------------------------------------------------------
    @staticmethod
    def scope_text(task):
        """把勾选了的判据配置压成一行短标签。

        勾了却还没配完（没填关键字 / 没取模板 / 没上传参考图）也要显示，
        否则用户会以为没保存成功。
        """
        checks = (task or {}).get('checks') or {}
        parts = []

        s = checks.get('state') or {}
        if s.get('on'):
            if s.get('mode') == 'ref':
                parts.append('状态：参考图' if (s.get('ref') or '').strip()
                             else '状态：待上传图')
            else:
                parts.append('状态：%s' % (s.get('expect') or '投入'))

        c = checks.get('text') or {}
        if c.get('on'):
            if c.get('mode', 'template') == 'ocr':
                raw = (c.get('keyword') or '').strip()
                if not raw:
                    parts.append('文字：待填关键字')
                else:
                    kw = [p.strip() for p in raw.split('|') if p.strip()]
                    parts.append('文字：' + (kw[0] if len(kw) <= 1 else
                                            '%s 等%d项' % (kw[0], len(kw))))
            else:
                parts.append('文字：模板' if c.get('template') else '文字：待取模板')

        m = checks.get('stamp') or {}
        if m.get('on'):
            from ..vision.stamp import FIELD_LABELS
            parts.append('指令：%s D=%ds' % (
                FIELD_LABELS.get(m.get('field', 'time'), '时刻'),
                int(m.get('D', 120))))

        return '　'.join(parts)

    def sync_scope(self, task):
        full = self.scope_text(task)
        if not full:
            self.scope.setText('')
            self.scope.setVisible(False)
            return
        fm = QFontMetrics(self.scope.font())
        self.scope.setText(fm.elidedText(full, Qt.ElideRight, 132))
        self.scope.setToolTip(full)
        self.scope.setVisible(True)

    def _on_map(self):
        return {k: bool((self.checks.get(k) or {}).get('on')) for k in CHECK_ORDER}

    def _on_name_edited(self):
        name = self.edit_name.text().strip()
        if not name:
            return
        self.renamed.emit(self.tid, name)

    def _on_checks_changed(self, keys):
        """下拉框里勾选变化 -> 逐项通知外部，未变化的项不发信号。"""
        now = {k: (k in keys) for k in CHECK_ORDER}
        for kind in CHECK_ORDER:
            before = bool((self.checks.get(kind) or {}).get('on'))
            if now[kind] != before:
                self.checks.setdefault(kind, {})['on'] = now[kind]
                self.checkToggled.emit(self.tid, kind, now[kind])
        self._sync_dot()

    def _on_toggle(self):
        self._enabled = not self._enabled
        self._sync_toggle()
        self.toggled.emit(self.tid, self._enabled)

    def _sync_toggle(self):
        if self._enabled:
            self.btn_run.setText('已启用')
            self.btn_run.setObjectName('ok')
            self.btn_run.setToolTip('点击停用这个区域（停用后不参与判定，配置保留）')
        else:
            self.btn_run.setText('已停用')
            self.btn_run.setObjectName('warn')
            self.btn_run.setToolTip('点击启用这个区域')
        self.btn_run.style().unpolish(self.btn_run)
        self.btn_run.style().polish(self.btn_run)

    # ------------------------------------------------------------------
    def _sync_dot(self):
        kinds = checks_on({'checks': self.checks})
        color = KIND_COLORS.get(kinds[0], '#C0C4CB') if kinds else '#C0C4CB'
        self.dot.setStyleSheet('background:%s;border-radius:4px;' % color)

    def _set_check_border(self, healthy):
        if healthy is False:
            color = '#D24B4A'
        elif healthy is None:
            color = '#C99A2E'
        else:
            color = '#E5E7EB'
        self.cmb.setStyleSheet('QComboBox{border:1px solid %s;}' % color)

    def sync_from_task(self, task):
        """外部改了配置后回填，不重建控件（重建会把展开的下拉框一起干掉）。"""
        self.checks = dict(task.get('checks') or {})
        self.cmb.set_checked_map(self._on_map())
        self.set_enabled(task.get('enabled', True))
        name = task.get('name') or ''
        if name and self.edit_name.text() != name and not self.edit_name.hasFocus():
            self.edit_name.setText(name)
        self._sync_dot()
        self.sync_scope(task)

    def set_enabled(self, on):
        self._enabled = bool(on)
        self._sync_toggle()

    def set_selected(self, sel):
        self.setProperty('selected', 'true' if sel else 'false')
        self.style().unpolish(self)
        self.style().polish(self)

    # ------------------------------------------------------------------
    def _show_detail(self, text):
        self._detail_full = text or ''
        fm = QFontMetrics(self.detail.font())
        width = max(40, self.detail.width() - 4)
        self.detail.setText(fm.elidedText(self._detail_full, Qt.ElideRight, width))
        self.detail.setToolTip(self._detail_full)

    def resizeEvent(self, ev):
        super(TaskRow, self).resizeEvent(ev)
        self._show_detail(self._detail_full)

    def update_verdict(self, v):
        if v is None:
            self.badge.setText('初始化')
            self.badge.setStyleSheet('color:#FFF;background:#8A8F98;'
                                     'border-radius:10px;padding:0 8px;')
            self._show_detail('等待采样…')
            self._set_check_border(True)
            return
        text, color = state_style(v.get('state'), v.get('healthy'))
        self.badge.setText(v.get('label') or text)
        self.badge.setStyleSheet('color:#FFFFFF;background:%s;'
                                 'border-radius:10px;padding:0 8px;' % color)
        self._show_detail(v.get('detail') or '')

        # 下拉框边框与悬停提示按各判据的实时结果刷新
        worst = True
        tips = []
        for kind, c in (v.get('checks') or {}).items():
            st = c.get('state')
            healthy = c.get('healthy')
            if healthy is False:
                worst = False
            elif healthy is None and worst is not False and st not in ('warmup', 'disabled'):
                worst = None
            tips.append('%s：%s　%s' % (CHECK_SHORT.get(kind, kind),
                                        state_style(st, healthy)[0],
                                        c.get('detail') or ''))
        self._set_check_border(worst)
        if tips:
            self.cmb.setToolTip('已勾选监测项（点开可增减）\n' + '\n'.join(tips))

    # ------------------------------------------------------------------
    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.selected.emit(self.tid)
        super(TaskRow, self).mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        self.configure.emit(self.tid)
        super(TaskRow, self).mouseDoubleClickEvent(ev)
