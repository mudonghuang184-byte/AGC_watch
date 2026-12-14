# -*- coding: utf-8 -*-
"""主界面用的小部件：指标曲线、多选下拉框。

（V2 时代的 RoiCard 卡片已被任务行取代，已删除，避免两套界面语义并存。）
"""

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF, QStandardItem, \
    QStandardItemModel
from PySide6.QtWidgets import (QComboBox, QLabel, QSizePolicy, QStyle,
                               QStyledItemDelegate, QStyleOptionViewItem, QWidget)


class ElidedLabel(QLabel):
    """窄栏只省略绘制的尾部，保留原文供悬停和辅助功能读取。"""

    def __init__(self, text):
        super().__init__(text)
        self.setTextFormat(Qt.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setToolTip(text)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):
        rect = self.contentsRect()
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(rect, Qt.AlignVCenter | Qt.AlignLeft, text)


class Sparkline(QWidget):
    """指标曲线：实线为当前判据的指标，虚线为阈值。

    不同判据的指标含义不同（卡死=变化率、状态=颜色占比、文字=相似度），
    所以阈值线和标题都由调用方传入，控件本身不认识判据类型。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(66)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._data = []
        self._thr = 0.015
        self._label = ''

    def set_series(self, data, threshold, label=''):
        self._data = list(data)[-180:]
        self._thr = float(threshold or 0.015)
        self._label = label
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#FFFFFF'))
        p.setRenderHint(QPainter.Antialiasing, True)
        r = self.rect().adjusted(8, 8, -8, -18)
        if not self._data:
            p.setPen(QColor('#8A8F98'))
            p.drawText(self.rect(), Qt.AlignCenter, '暂无数据')
            return

        peak = max(max(self._data), self._thr * 1.6, 0.01)
        thr_y = r.bottom() - self._thr / peak * r.height()
        p.setPen(QPen(QColor('#D24B4A'), 1, Qt.DashLine))
        p.drawLine(r.left(), int(thr_y), r.right(), int(thr_y))

        n = len(self._data)
        poly = QPolygonF()
        for i, v in enumerate(self._data):
            x = r.left() + (r.width() * i / float(max(1, n - 1)))
            y = r.bottom() - (v / peak) * r.height()
            poly.append(QPointF(x, y))
        p.setPen(QPen(QColor('#1B5FA8'), 1.4))
        p.drawPolyline(poly)

        p.setPen(QColor('#8A8F98'))
        p.drawText(QRectF(r.left(), self.height() - 15, r.width() - 80, 14),
                   Qt.AlignLeft | Qt.AlignVCenter, self._label or '指标')
        p.drawText(QRectF(r.right() - 80, self.height() - 15, 80, 14),
                   Qt.AlignRight | Qt.AlignVCenter, '阈值 %.3f' % self._thr)


# ----------------------------------------------------------------------
# 多选下拉框
# ----------------------------------------------------------------------
class _CheckDelegate(QStyledItemDelegate):
    """下拉列表中的一行：自绘方块勾选框 + 判据主色文字。

    不用系统勾选指示器，是因为它在 QComboBox 弹出层里会被 QSS 的
    QAbstractItemView 规则吃掉高亮态，勾没勾看不清；自绘一遍反而更稳。
    注意 index.data(CheckStateRole) 返回的是 int，而 Qt.Checked 是枚举，
    两者直接 == 恒为 False（本项目踩过一次：勾选框全空但文字摘要是对的）。
    """

    ROW_H = 26
    CHECKED = Qt.CheckState.Checked.value

    def sizeHint(self, opt, idx):
        return QSize(56, self.ROW_H)

    def paint(self, p, opt, idx):
        p.save()
        p.setRenderHint(QPainter.Antialiasing, True)
        r = opt.rect
        if opt.state & QStyle.StateFlag.State_MouseOver:
            p.fillRect(r, QColor('#F0F5FC'))
        elif opt.state & QStyle.StateFlag.State_Selected:
            p.fillRect(r, QColor('#E8F0FA'))

        raw = idx.data(Qt.CheckStateRole)
        checked = (getattr(raw, 'value', raw) or 0) == self.CHECKED
        box = QRect(r.left() + 9, r.top() + (r.height() - 14) // 2, 14, 14)
        if checked:
            p.setPen(Qt.NoPen)
            p.setBrush(QColor('#1B5FA8'))
        else:
            p.setPen(QPen(QColor('#C9CED6'), 1))
            p.setBrush(QColor('#FFFFFF'))
        p.drawRoundedRect(box, 3, 3)
        if checked:
            p.setPen(QPen(QColor('#FFFFFF'), 1.8))
            p.drawLine(box.left() + 3, box.center().y() + 1,
                       box.center().x(), box.bottom() - 3)
            p.drawLine(box.center().x(), box.bottom() - 3,
                       box.right() - 3, box.top() + 3)

        color = QColor(idx.data(Qt.UserRole + 3) or '#1F2430')
        p.setPen(color)
        tr = QRect(box.right() + 8, r.top(), r.width() - box.width() - 24, r.height())
        p.drawText(tr, Qt.AlignLeft | Qt.AlignVCenter, idx.data(Qt.DisplayRole))
        p.restore()


class CheckComboBox(QComboBox):
    """多选下拉框：点开列表后逐项打勾，列表保持打开，可连续勾选多项。

    QComboBox 默认点中一项就收起，想多选只能反复展开，所以这里拦掉视图
    的鼠标释放事件，自己翻转勾选并 return True——弹层因此不会关闭。
    显示文字交给可编辑文本框（只读），这是 QComboBox 里唯一能完全自定义
    摘要文字的位置。
    """

    changed = Signal(list)                       # 当前勾选的 key 列表

    def __init__(self, items, placeholder='未选', parent=None):
        super(CheckComboBox, self).__init__(parent)
        self._placeholder = placeholder
        self._labels = {}
        self.setEditable(True)
        self.lineEdit().setReadOnly(True)
        self.setInsertPolicy(QComboBox.NoInsert)
        self.setMinimumContentsLength(6)
        self.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMaxVisibleItems(8)
        self.setCursor(Qt.PointingHandCursor)

        model = QStandardItemModel(self)
        for item in items:
            key, label = item[0], item[1]
            color = item[2] if len(item) > 2 else '#1F2430'
            it = QStandardItem(label)
            it.setData(key, Qt.UserRole + 1)
            it.setData(color, Qt.UserRole + 3)
            it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            model.appendRow(it)
            self._labels[key] = label
        self.setModel(model)
        self.setCurrentIndex(-1)
        self.setItemDelegate(_CheckDelegate(self))
        self.view().setMouseTracking(True)
        self.view().viewport().installEventFilter(self)
        self._sync_text()

    # ------------------------------------------------------------------
    def keys(self):
        m = self.model()
        out = []
        for i in range(m.rowCount()):
            it = m.item(i)
            if it is not None and it.checkState() == Qt.Checked:
                out.append(it.data(Qt.UserRole + 1))
        return out

    def is_checked(self, key):
        return key in self.keys()

    def set_checked(self, key, on, notify=False):
        m = self.model()
        for i in range(m.rowCount()):
            it = m.item(i)
            if it is not None and it.data(Qt.UserRole + 1) == key:
                it.setCheckState(Qt.Checked if on else Qt.Unchecked)
                break
        self._sync_text()
        if notify:
            self.changed.emit(self.keys())

    def set_checked_map(self, mapping):
        """批量设置勾选状态，不触发 changed（用于界面回填）。"""
        m = self.model()
        for i in range(m.rowCount()):
            it = m.item(i)
            if it is None:
                continue
            key = it.data(Qt.UserRole + 1)
            if key in mapping:
                it.setCheckState(Qt.Checked if mapping[key] else Qt.Unchecked)
        self._sync_text()

    def set_placeholder(self, text):
        self._placeholder = text
        self._sync_text()

    # ------------------------------------------------------------------
    def _sync_text(self):
        keys = self.keys()
        text = '·'.join(self._labels.get(k, k) for k in keys) or self._placeholder
        self.lineEdit().setText(text)
        self.lineEdit().setCursorPosition(0)       # 长文本别只显示尾巴

    def toggle_index(self, idx):
        it = self.model().itemFromIndex(idx)
        if it is None:
            return
        it.setCheckState(Qt.Unchecked if it.checkState() == Qt.Checked
                         else Qt.Checked)
        self._sync_text()
        self.changed.emit(self.keys())

    def eventFilter(self, obj, ev):
        if obj is self.view().viewport():
            if ev.type() == QEvent.MouseButtonRelease:
                idx = self.view().indexAt(ev.pos())
                if idx.isValid():
                    self.toggle_index(idx)
                    return True                     # 吞掉：弹层保持展开
            elif ev.type() == QEvent.KeyPress and \
                    ev.key() in (Qt.Key_Space, Qt.Key_Return, Qt.Key_Enter):
                idx = self.view().currentIndex()
                if idx.isValid():
                    self.toggle_index(idx)
                    return True
        return super(CheckComboBox, self).eventFilter(obj, ev)

    def mousePressEvent(self, ev):
        # 点整块控件都展开（否则点到文本框只是把光标放进去）
        if ev.button() == Qt.LeftButton:
            self.showPopup()
            return
        super(CheckComboBox, self).mousePressEvent(ev)
