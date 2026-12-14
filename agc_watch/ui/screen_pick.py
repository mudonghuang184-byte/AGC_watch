# -*- coding: utf-8 -*-
"""全屏遮罩：在桌面上框出要监视的一块或几块区域。

做什么
------
打开时先把目标显示器抓成一张静态图铺满全屏，用户在图上拖出矩形，
松手即记下一块。可以连续拖出多块（多区域模式），最后一次性返回
每块的 0~1 比例坐标。存比例不存像素——换分辨率、换显示器、
显示器缩放改了都不会失效。

为什么用静态图而不是实时画面
----------------------------
遮罩本身是全屏置顶窗口，如果实时抓屏，抓到的就是自己（越叠越黑）。
静态图还有一个好处：拖框时画面不会动，边界更好对。

交互
----
    左键拖拽    框出一块（多区域模式下可继续框下一块）
    右键点方块  删掉这一块；点在空白处则取消整个框选
    Delete      删掉最后一块
    松手        单区域模式：直接确认；多区域模式：继续等下一块
    Enter       确认已框好的全部
    Esc         取消
    小于 8×8 像素的拖拽当误触，忽略
"""

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QDialog

_MIN_PX = 8
_ACCENT = '#12A594'


class ScreenPickDialog(QDialog):
    """返回值：result_rect（单块）/ result_rects（多块），都是 0~1 比例。"""

    def __init__(self, index=0, parent=None, multi=False):
        super(ScreenPickDialog, self).__init__(parent)
        self.multi = bool(multi)
        self.result_rect = None
        self.result_rects = []
        self._pm = QPixmap()
        self._start = None
        self._cur = None
        self.setWindowTitle('框选监视区域' if not multi else '框选监视区域（可多块）')
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool)
        self.setCursor(Qt.CrossCursor)
        self.setMouseTracking(True)
        self._grab(index)

    # ------------------------------------------------------------------
    def _grab(self, index):
        screens = QGuiApplication.screens()
        if not 0 <= index < len(screens):
            return
        scr = screens[index]
        self._scr = scr
        self._pm = scr.grabWindow(0)
        g = scr.geometry()
        self.setGeometry(g)
        self._origin = g.topLeft()

    def showEvent(self, ev):
        super(ScreenPickDialog, self).showEvent(ev)
        self.raise_()
        self.activateWindow()
        self.setFocus(Qt.ActiveWindowFocusReason)

    # ------------------------------------------------------------------
    def _sel_px(self):
        if self._start is None or self._cur is None:
            return QRect()
        return QRect(self._start, self._cur).normalized()

    def _px_to_norm(self, r):
        """控件坐标 QRect -> 0~1 比例（相对整块屏幕）。"""
        w = float(max(1, self.width()))
        h = float(max(1, self.height()))
        return [round(r.x() / w, 4), round(r.y() / h, 4),
                round(r.width() / w, 4), round(r.height() / h, 4)]

    def _norm_to_px(self, n):
        return QRectF(n[0] * self.width(), n[1] * self.height(),
                      n[2] * self.width(), n[3] * self.height())

    # ------------------------------------------------------------------
    def paintEvent(self, ev):
        p = QPainter(self)
        r = self.rect()
        if not self._pm.isNull():
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            p.drawPixmap(r, self._pm)
        else:
            p.fillRect(r, QColor('#14161A'))

        # 未选区整体压暗，让"框里"清楚、"框外"退后
        p.fillRect(r, QColor(8, 10, 14, 150))

        def _draw_bright(src_rect):
            if self._pm.isNull():
                return
            sw = self._pm.width() / float(max(1, r.width()))
            sh = self._pm.height() / float(max(1, r.height()))
            src = QRect(int(src_rect.x() * sw), int(src_rect.y() * sh),
                        max(1, int(src_rect.width() * sw)),
                        max(1, int(src_rect.height() * sh)))
            p.drawPixmap(src_rect, self._pm, src)

        for n in self.result_rects:
            box = self._norm_to_px(n)
            _draw_bright(box)
            p.setPen(QPen(QColor(_ACCENT), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(box)

        sel = self._sel_px()
        if not sel.isEmpty():
            _draw_bright(QRectF(sel))
            p.setPen(QPen(QColor(_ACCENT), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(sel)

        # 每块左上角的序号：多块时一眼能对上"第几块"
        for i, n in enumerate(self.result_rects, 1):
            box = self._norm_to_px(n)
            tag = QRectF(box.x(), box.y(), 22, 18)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(18, 165, 148, 235))
            p.drawRoundedRect(tag, 4, 4)
            p.setPen(QColor('#FFFFFF'))
            p.setFont(QFont(self.font().family(), 9))
            p.drawText(tag, Qt.AlignCenter, str(i))

        self._paint_hint(p, r)
        if not sel.isEmpty():
            self._paint_size(p, r, sel)

    def _paint_hint(self, p, r):
        p.setFont(QFont(self.font().family(), 11))
        if self.multi:
            n = len(self.result_rects)
            txt = ('拖动框出监视区域（可连续框多块）　·　已框 %d 块　·　'
                   '右键删一块　·　Enter 完成　·　Esc 取消' % n)
        else:
            txt = '拖动鼠标框出要监视的屏幕区域　·　松手确认　·　Esc 取消'
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(txt) + 28
        box = QRectF((r.width() - tw) / 2.0, 18, tw, 34)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(20, 22, 26, 220))
        p.drawRoundedRect(box, 8, 8)
        p.setPen(QColor('#FFFFFF'))
        p.drawText(box, Qt.AlignCenter, txt)

    def _paint_size(self, p, r, sel):
        # 尺寸提示跟着选区右下角，按原图的实际像素算
        kx = self._pm.width() / float(max(1, r.width())) if not self._pm.isNull() else 1.0
        ky = self._pm.height() / float(max(1, r.height())) if not self._pm.isNull() else 1.0
        label = '%d × %d 像素' % (int(sel.width() * kx), int(sel.height() * ky))
        p.setFont(QFont(self.font().family(), 9))
        fm2 = p.fontMetrics()
        lw = fm2.horizontalAdvance(label) + 14
        lx = min(max(sel.right() - lw, 4), r.width() - lw - 4)
        ly = sel.bottom() + 6
        if ly > r.height() - 26:
            ly = max(4, sel.top() - 24)
        tag = QRectF(lx, ly, lw, 20)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(18, 165, 148, 235))
        p.drawRoundedRect(tag, 4, 4)
        p.setPen(QColor('#FFFFFF'))
        p.drawText(tag, Qt.AlignCenter, label)

    # ------------------------------------------------------------------
    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self._start = ev.position().toPoint()
            self._cur = self._start
            self.update()
            return
        if ev.button() == Qt.RightButton:
            if self.multi and self._remove_at(ev.position()):
                self.update()
                return
            self.reject()

    def mouseMoveEvent(self, ev):
        if self._start is not None:
            self._cur = ev.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, ev):
        if ev.button() != Qt.LeftButton or self._start is None:
            return
        self._cur = ev.position().toPoint()
        sel = self._sel_px()
        self._start = None
        self._cur = None
        if sel.width() < _MIN_PX or sel.height() < _MIN_PX:
            # 太小当误触：清掉重来，不直接关窗，省得用户再点一次按钮
            self.update()
            return
        self.result_rects.append(self._px_to_norm(sel))
        if not self.multi:
            self._accept_now()
            return
        self.update()

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            self.reject()
            return
        if ev.key() in (Qt.Key_Return, Qt.Key_Enter):
            if self.result_rects:
                self._accept_now()
            elif not self._sel_px().isEmpty():
                self.result_rects.append(self._px_to_norm(self._sel_px()))
                self._accept_now()
            return
        if self.multi and ev.key() in (Qt.Key_Backspace, Qt.Key_Delete):
            if self.result_rects:
                self.result_rects.pop()
                self.update()
            return
        super(ScreenPickDialog, self).keyPressEvent(ev)

    # ------------------------------------------------------------------
    def _remove_at(self, pos):
        """右键点在已框的方块上 -> 删掉它（后框的优先，方便叠着改）。"""
        for i in range(len(self.result_rects) - 1, -1, -1):
            if self._norm_to_px(self.result_rects[i]).contains(pos):
                self.result_rects.pop(i)
                return True
        return False

    def _accept_now(self):
        self.result_rects = [r for r in self.result_rects if r]
        self.result_rect = list(self.result_rects[0]) if self.result_rects else None
        self.accept()


def pick_region(index=0, parent=None):
    """弹一次全屏遮罩，返回一块 0~1 比例 [x, y, w, h]，取消返回 None。"""
    dlg = ScreenPickDialog(index=index, parent=parent, multi=False)
    if dlg.exec() == QDialog.Accepted:
        return dlg.result_rect
    return None


def pick_screen_task(index=0, parent=None):
    """整屏模式首框：直接用框选时的原始底图标定，不启动监测。"""
    dlg = ScreenPickDialog(index=index, parent=parent, multi=False)
    try:
        if dlg._pm.isNull():
            return None, None
        accepted = dlg.exec() == QDialog.Accepted
        return (dlg.result_rect if accepted else None), dlg._pm.toImage()
    finally:
        dlg.deleteLater()


def pick_regions(index=0, parent=None):
    """弹一次全屏遮罩，可连续框多块，返回 [[x,y,w,h], ...]，取消返回 None。"""
    dlg = ScreenPickDialog(index=index, parent=parent, multi=True)
    if dlg.exec() == QDialog.Accepted and dlg.result_rects:
        return [list(r) for r in dlg.result_rects]
    return None
