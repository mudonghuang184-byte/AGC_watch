# -*- coding: utf-8 -*-
"""桌面上的"可移动虚线框"：框选完把范围留在屏幕上，随时能拖。

为什么要有它
------------
框选是一次性动作（全屏遮罩拖一下），但实际使用时区域位置经常要微调：
AGC 窗口被拉大、任务栏换位置、旁边多开一个窗口。以前只能删掉区域重新框，
一删就丢判据配置。留一道虚线框在屏幕上，拖一拖就能改，改动实时同步成任务框。

三个必须守住的点
----------------
1. **中间必须完全透明且鼠标穿透**。框正好压在 AGC 画面上，用户还要在里面
   点压板、翻画面。如果整块窗口铺上去，点击会落在框上，表现就是"点不动"。
   做法是 `setMask()` 把内部整块从窗口形状里减掉，只剩一圈边框；
   于是边框成了拖拽抓手，内部鼠标直接落到桌面上。
2. **抓屏不能抓到它**。帧差判据吃的是整屏画面，如果框被截进去，拖动时
   "画面在变"会把真正的卡死掩盖掉。用 `SetWindowDisplayAffinity` 的
   WDA_EXCLUDEFROMCAPTURE 让这块窗口对所有截屏/录屏隐身。
   系统不支持（Win10 2004 以前）时静默降级：框照常显示，只是抓得到，
   代价是拖动那几秒不判卡死，松手后帧差自然恢复。
3. **拖动结束才回写配置**。拖动过程里每 1px 都改配置会反复落盘 + 重启判据，
   表现为窗口卡顿。松手发一次 `moved` 就够了。
"""

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget

# 视觉线宽 / 可抓取环的宽度（往外扩，避免压住框内画面）
BORDER = 2
GRAB = 10
MIN_W = 40          # 最小宽高（像素）：再小就抓不住了，也框不住任何东西
MIN_H = 24

_WDA_EXCLUDE = 0x11


def _exclude_from_capture(widget):
    """让窗口不出现在任何截屏里（Win10 2004+）。成功返回 True。"""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        hwnd = int(widget.winId())
        return bool(user32.SetWindowDisplayAffinity(hwnd, _WDA_EXCLUDE))
    except Exception:
        return False


class ScreenFrame(QWidget):
    """一块区域对应一个虚线框。只画一圈边框，内部透明且穿透。"""

    moved = Signal(str, list)      # (region id, [x, y, w, h] 0~1 占屏比例)
    removeRequested = Signal(str)
    picked = Signal(str)           # 双击边框：让主界面选中这条任务

    def __init__(self, rid, rect, screen_geo, parent=None):
        super(ScreenFrame, self).__init__(parent)
        self.rid = rid
        self._geo = QRect(screen_geo)
        self._rect = list(rect)
        self._drag = None
        self._hidden_from_capture = False
        self._running = False
        self._locked = False
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                            | Qt.Tool | Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip('拖动可移动这块监视区域；拖边角可改大小；'
                        '右键删除或打开该任务的配置')
        self._apply_rect()

    # ------------------------------------------------------------------
    def rect_ratio(self):
        return list(self._rect)

    def set_rect(self, rect, screen_geo=None):
        """来自配置的更新（别人的框动过 / 配置重新加载）。不触发 moved。"""
        if screen_geo is not None:
            self._geo = QRect(screen_geo)
        self._rect = list(rect)
        self._apply_rect()
        self.update()

    def set_running(self, on):
        """监测中 = 蓝色虚线；停止了 = 灰色虚线（蹲在屏上但没在判）。"""
        on = bool(on)
        if on != self._running:
            self._running = on
            self.update()

    def locked(self):
        return self._locked

    def set_locked(self, on):
        """锁定：边框不能再拖、右键菜单也不出，防止值班时误碰挪了区域。

        视觉上从"虚线"变"实线"——虚线在大多数软件里意味着"可拖动"，
        锁着还画虚线等于骗人去拖。
        """
        on = bool(on)
        if on == self._locked:
            return
        self._locked = on
        self._drag = None
        self.setCursor(Qt.ArrowCursor if on else Qt.SizeAllCursor)
        self.setToolTip('区域已锁定：点工具栏「锁定」解锁后才能拖动或改大小'
                        if on else
                        '拖动可移动这块监视区域；拖边角可改大小；'
                        '右键删除或打开该任务的配置')
        self.update()

    def _apply_rect(self):
        g = self._geo
        x = g.x() + self._rect[0] * g.width()
        y = g.y() + self._rect[1] * g.height()
        w = max(MIN_W, self._rect[2] * g.width())
        h = max(MIN_H, self._rect[3] * g.height())
        # 往外扩一圈 GRAB，边框画在扩出来的这一圈上，视觉上不压住框内画面
        self.setGeometry(QRect(int(round(x)) - GRAB, int(round(y)) - GRAB,
                               int(round(w)) + GRAB * 2,
                               int(round(h)) + GRAB * 2))
        self._apply_mask()

    def _apply_mask(self):
        """窗口形状 = 整块矩形 - 内部矩形。剩下的只有一环边框，内部点击穿透。"""
        from PySide6.QtGui import QRegion
        w, h = self.width(), self.height()
        if w <= GRAB * 2 or h <= GRAB * 2:
            return
        outer = QRegion(QRect(0, 0, w, h))
        inner = QRegion(QRect(GRAB, GRAB, w - GRAB * 2, h - GRAB * 2))
        self.setMask(outer.subtracted(inner))

    # ------------------------------------------------------------------
    def showEvent(self, ev):
        super(ScreenFrame, self).showEvent(ev)
        if not self._hidden_from_capture:
            self._hidden_from_capture = _exclude_from_capture(self)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        # 边框画在"内部矩形"的四条边上（也就是 GRAB 环的内侧）
        r = QRectF(GRAB, GRAB, self.width() - GRAB * 2, self.height() - GRAB * 2)
        r.adjust(-1, -1, 0, 0)
        # 先铺一条极淡的白线：浅色桌面（Excel/白底网页）上单画蓝虚线会看不清
        p.setPen(QPen(QColor(255, 255, 255, 150), BORDER + 2))
        p.drawRect(r)
        pen = QPen(QColor('#1B5FA8' if self._running else '#8A8F98'),
                   BORDER, Qt.SolidLine if self._locked else Qt.DashLine)
        if not self._locked:
            pen.setDashPattern([4, 3])
        p.setPen(pen)
        p.setBrush(Qt.NoBrush)
        p.drawRect(r)

    # ------------------------------------------------------------------
    def _hit(self, pos):
        """判断这次按在哪儿：只有四个"角"是缩放，其余边框段都是整体移动。

        为什么要这么分：中间的整块被 mask 挖掉了（好让点击穿透到 AGC 软件），
        鼠标只能落在这一圈边框上。如果按"离哪条边近"来定，任何一下都会被
        当成缩放，框就永远挪不动了——拖边框 = 挪位置才是直觉。
        """
        m = GRAB + 4
        left = pos.x() < m
        right = pos.x() > self.width() - m
        top = pos.y() < m
        bottom = pos.y() > self.height() - m
        if (left or right) and (top or bottom):
            return (left, right, top, bottom)
        return (False, False, False, False)

    def mousePressEvent(self, ev):
        if self._locked:
            return                      # 锁定时连右键菜单也不出：删除是误碰的重灾区
        if ev.button() == Qt.RightButton:
            self._context_menu(ev.globalPosition().toPoint())
            return
        if ev.button() != Qt.LeftButton:
            return
        self._drag = {'origin': ev.globalPosition().toPoint(),
                      'geo': QRect(self.geometry()),
                      'edges': self._hit(ev.position().toPoint())}
        ev.accept()

    def mouseMoveEvent(self, ev):
        if self._locked:
            self.setCursor(Qt.ArrowCursor)
            return
        if self._drag is None:
            l, r, t, b = self._hit(ev.position().toPoint())
            if (l and t) or (r and b):
                self.setCursor(Qt.SizeFDiagCursor)
            elif (r and t) or (l and b):
                self.setCursor(Qt.SizeBDiagCursor)
            else:
                self.setCursor(Qt.SizeAllCursor)
            return
        d = ev.globalPosition().toPoint() - self._drag['origin']
        g = QRect(self._drag['geo'])
        l, r, t, b = self._drag['edges']
        if not (l or r or t or b):
            g.translate(d)
        else:
            if l:
                g.setLeft(min(g.left() + d.x(), g.right() - MIN_W - GRAB * 2))
            if r:
                g.setRight(max(g.right() + d.x(), g.left() + MIN_W + GRAB * 2))
            if t:
                g.setTop(min(g.top() + d.y(), g.bottom() - MIN_H - GRAB * 2))
            if b:
                g.setBottom(max(g.bottom() + d.y(), g.top() + MIN_H + GRAB * 2))
        self.setGeometry(g)
        self._apply_mask()

    def mouseReleaseEvent(self, ev):
        if self._drag is None:
            return
        self._drag = None
        self._commit()

    def mouseDoubleClickEvent(self, ev):
        self.picked.emit(self.rid)

    def _commit(self):
        """把当前几何换算回 0~1 比例，超出屏幕就夹住。"""
        g = self._geo
        if g.width() <= 0 or g.height() <= 0:
            return
        x = (self.x() + GRAB - g.x()) / float(g.width())
        y = (self.y() + GRAB - g.y()) / float(g.height())
        w = (self.width() - GRAB * 2) / float(g.width())
        h = (self.height() - GRAB * 2) / float(g.height())
        x = min(max(0.0, x), 1.0)
        y = min(max(0.0, y), 1.0)
        w = min(max(0.02, w), 1.0 - x)
        h = min(max(0.02, h), 1.0 - y)
        new = [round(x, 4), round(y, 4), round(w, 4), round(h, 4)]
        if new == self._rect:
            return
        self._rect = new
        self._apply_rect()      # 越界时把框拉回屏幕内，别让它停在屏幕外
        self.moved.emit(self.rid, list(new))

    def _context_menu(self, global_pos):
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        act_cfg = menu.addAction('配置这个任务…')
        menu.addSeparator()
        act_del = menu.addAction('删除这块区域')
        act = menu.exec(global_pos)
        if act is act_cfg:
            self.picked.emit(self.rid)
        elif act is act_del:
            self.removeRequested.emit(self.rid)


class ScreenFrames(QObject):
    """给当前所有区域挂上虚线框，并按需显示/隐藏。"""

    moved = Signal(str, list)
    removeRequested = Signal(str)
    picked = Signal(str)

    def __init__(self, parent=None):
        super(ScreenFrames, self).__init__(parent)
        self._frames = {}
        self._visible = False
        self._running = False
        self._locked = False

    def set_locked(self, on):
        self._locked = bool(on)
        for f in self._frames.values():
            f.set_locked(self._locked)

    def set_visible(self, on):
        self._visible = bool(on)
        for f in self._frames.values():
            f.setVisible(self._visible)

    def set_running(self, on):
        self._running = bool(on)
        for f in self._frames.values():
            f.set_running(self._running)

    def set_regions(self, screen_geo, regions):
        """按配置同步：新增的建框，还在的挪位置，没了的一起收掉。"""
        if screen_geo is None:
            self.clear()
            return
        live = set()
        for r in regions or []:
            rid = str(r.get('id') or '')
            rect = list(r.get('rect') or [])
            if not rid or len(rect) != 4:
                continue
            live.add(rid)
            f = self._frames.get(rid)
            if f is None:
                f = ScreenFrame(rid, rect, screen_geo, parent=None)
                f.moved.connect(self.moved)
                f.removeRequested.connect(self.removeRequested)
                f.picked.connect(self.picked)
                f.set_running(self._running)
                f.set_locked(self._locked)      # 锁定期间新建的框也要锁上
                self._frames[rid] = f
            else:
                f.set_rect(rect, screen_geo)
            f.setVisible(self._visible)
        for rid in list(self._frames):
            if rid not in live:
                self._frames.pop(rid).deleteLater()

    def clear(self):
        for f in self._frames.values():
            f.hide()
            f.deleteLater()
        self._frames = {}

    def count(self):
        return len(self._frames)

    def rects(self):
        return dict((rid, f.rect_ratio()) for rid, f in self._frames.items())
