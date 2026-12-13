# -*- coding: utf-8 -*-
"""画面预览控件：显示采集画面 + ROI 叠加 + 鼠标框选 / 移动 / 缩放。

交互约定（和大部分截图/标注工具一致）：
    「框选新任务」待命时拖拽空白处   新建区域（十字光标）
    框内拖拽        移动区域
    拖四角 / 四边   缩放区域（八个手柄）
    Shift + 拖角    锁定长宽比
    方向键          微调 1 像素，Shift+方向键 10 像素
    双击框内        打开该区域的配置弹窗
    Delete          删除选中区域
    Esc             取消框选待命
    锁定（工具栏）  以上编辑动作全部停用：不框选、不移动、不缩放、不删除，
                    画面上会挂一行"区域已锁定"，防止值班时误碰改坏区域

光标规则（V4.2）：平时是普通箭头，只有点了"框选新任务"进入待命态才变十字，
框完自动退出待命。这样误拖空白处不会凭空多出一个区域，也不会一直顶着十字
光标让人以为软件卡在某个模式里。Alt+拖拽保留为老手快捷键，可不点按钮直接框。

缩放时右下角实时显示像素尺寸，方便按 AGC 界面上的实际控件大小对齐。
坐标只在界面里换算，对外永远是 0~1 的比例，换分辨率不失效。
"""

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from . import CHECK_SHORT, KIND_COLORS
from .icon import idle_pixmap
from .imaging import scale_image

HANDLE = 9          # 手柄边长（像素）
HIT_PAD = 5         # 手柄命中扩展（像素），手抖也能抓到
MIN_PX = 8          # 区域最小边长（画面像素），防止缩成一条线

_CURSORS = {
    'tl': Qt.SizeFDiagCursor, 'br': Qt.SizeFDiagCursor,
    'tr': Qt.SizeBDiagCursor, 'bl': Qt.SizeBDiagCursor,
    'l': Qt.SizeHorCursor, 'r': Qt.SizeHorCursor,
    't': Qt.SizeVerCursor, 'b': Qt.SizeVerCursor,
}


class PreviewWidget(QWidget):
    roiCreated = Signal(list)            # [x, y, w, h]
    roiChanged = Signal(str, list)       # tid, [x, y, w, h]
    roiDeleted = Signal(str)
    roiSelected = Signal(str)
    roiActivated = Signal(str)           # 双击，打开配置
    armedChanged = Signal(bool)          # 框选待命态变化

    def __init__(self, parent=None):
        super().__init__(parent)
        # 尺寸由外层 AspectBox（16:9 舞台）统一分配，这里不设硬下限，
        # 否则 16:9 算出来的高度一旦小于这个下限，setGeometry 会被顶破比例。
        self.setMinimumSize(0, 0)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setCursor(Qt.ArrowCursor)    # 平时就是普通鼠标指针

        self._img = None                 # QImage
        self._img_rect = QRect()         # 图像在控件内的绘制区域
        self._scaled = None              # 已按控件像素缩好的图（每帧只算一次）
        self._scaled_key = None
        self._idle_text = '尚未开始采集'  # 没画面时图标下面那行字
        self._rois = []                  # [{'name','label','rect','kinds'}]
        self._selected = None
        self._armed = False              # 点了"框选新任务"，等一次拖拽
        self._editable = True            # 测试界面里设 False：只看不改
        self._locked = False             # 锁定位置与大小（防误碰）

        self._mode = None                # create / move / resize
        self._active = None
        self._corner = None
        self._start = None               # QPointF 归一化
        self._orig = None
        self._tmp = None
        self._drag_hint = ''

    # ------------------------------------------------------------------
    def set_frame(self, img):
        if img is None or img.isNull():
            # 传 None = 回到空态（没开始 / 已停止）。这里必须真的清掉旧帧，
            # 否则"点了停止但画面还停在最后一帧"，看着像还在采。
            self.clear()
            return
        self._img = img
        self._scaled = None              # 新帧，缩放缓存作废
        self._scaled_key = None
        self.update()

    def clear(self):
        self._img = None
        self._scaled = None
        self._scaled_key = None
        self._img_rect = QRect()
        self.update()

    def set_idle_text(self, text):
        """空态图标下面那行字：说明现在是"没开始"还是"已停止"。"""
        text = str(text or '')
        if text != self._idle_text:
            self._idle_text = text
            if self._img is None:
                self.update()

    def set_rois(self, rois):
        self._rois = rois
        names = [r['name'] for r in rois]
        if self._selected not in names:
            self._selected = names[0] if names else None
        self.update()

    def set_selected(self, name):
        self._selected = name
        self.update()

    def selected(self):
        return self._selected

    def dragging(self):
        """正在拖框/缩框。外部定时刷新 ROI 时要避开，否则会把拖动值覆盖掉。"""
        return self._mode is not None

    # ------------------------------------------------------------------
    def armed(self):
        return self._armed

    def set_armed(self, on):
        """进入 / 退出"框选待命"。待命时画十字光标，框完一次自动退出。"""
        on = bool(on) and self._editable and not self._locked
        if self._armed == on:
            return
        self._armed = on
        self.setCursor(Qt.CrossCursor if on else Qt.ArrowCursor)
        self.armedChanged.emit(on)
        self.update()

    def set_editable(self, on):
        """只读模式：可以叠加显示区域，但不能框选、拖动、缩放。

        测试界面用它把主界面的区域"投影"到一个独立窗口里看，改不了原配置。
        """
        self._editable = bool(on)
        if not self._editable:
            self.set_armed(False)
            self.setCursor(Qt.ArrowCursor)

    def locked(self):
        return self._locked

    def set_locked(self, on):
        """锁定：不能再框选 / 移动 / 缩放 / 删除，防止值班时误碰改坏区域。

        和 set_editable 的区别：editable 是"这个窗口只是投影，没有编辑能力"，
        locked 是"现在先别动，要改就解锁"——锁着的时候画面上不画缩放手柄、
        光标就是普通箭头，误拖空白处也不会凭空多出一块。
        """
        on = bool(on)
        if on == self._locked:
            return
        self._locked = on
        if on:
            self.set_armed(False)
            self._mode = None
            self._active = None
            self._corner = None
            self._drag_hint = ''
            self.setCursor(Qt.ArrowCursor)
        self.update()

    # ------------------------------------------------------------------
    def _fit_rect(self):
        """按保持比例的方式把图像放进控件，返回 QRect。"""
        if self._img is None or self.width() <= 2:
            return QRect()
        iw, ih = self._img.width(), self._img.height()
        ww, wh = self.width(), self.height()
        scale = min(float(ww) / iw, float(wh) / ih)
        w, h = int(iw * scale), int(ih * scale)
        return QRect((ww - w) // 2, (wh - h) // 2, w, h)

    def _paint_image(self):
        """取出这一帧"该显示成什么像素"的图，按控件物理像素缩好并缓存。

        只在"帧换了"或"控件尺寸变了"时重算。尺寸不变时每帧仍要重算一次
        （每帧内容都不同），但这是每帧一次 cv2.resize，1080p → 900 宽约 3ms，
        30fps 下完全划得来；换来的是一眼能看出来的清晰度差别。
        """
        if self._img is None or self._img_rect.isEmpty():
            return None
        dpr = float(self.devicePixelRatioF() or 1.0)
        tw = max(1, int(round(self._img_rect.width() * dpr)))
        th = max(1, int(round(self._img_rect.height() * dpr)))
        key = (self._img.cacheKey(), tw, th)
        if self._scaled is not None and self._scaled_key == key:
            return self._scaled
        img = scale_image(self._img, tw, th)
        if img is None:
            return None
        if img is self._img:              # 尺寸刚好一致：改 dpr 会污染原帧
            img = img.copy()
        img.setDevicePixelRatio(dpr)
        self._scaled, self._scaled_key = img, key
        return img

    def _to_norm(self, pos):
        r = self._fit_rect()
        if r.isEmpty():
            return None
        x = (pos.x() - r.x()) / float(r.width())
        y = (pos.y() - r.y()) / float(r.height())
        return QPointF(min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0))

    def _rect_px(self, rect):
        r = self._fit_rect()
        x, y, w, h = rect
        return QRectF(r.x() + x * r.width(), r.y() + y * r.height(),
                      w * r.width(), h * r.height())

    def _handles(self, rect):
        """八个手柄：四角 + 四边中点。小区域自动收拢，避免手柄互相压住。"""
        px = self._rect_px(rect)
        pad = min(HANDLE / 2.0, max(2.0, min(px.width(), px.height()) / 3.0))
        cx, cy = px.center().x(), px.center().y()
        pts = {
            'tl': QPointF(px.left(), px.top()),
            'tr': QPointF(px.right(), px.top()),
            'bl': QPointF(px.left(), px.bottom()),
            'br': QPointF(px.right(), px.bottom()),
            't': QPointF(cx, px.top()),
            'b': QPointF(cx, px.bottom()),
            'l': QPointF(px.left(), cy),
            'r': QPointF(px.right(), cy),
        }
        return dict((k, QRectF(p.x() - pad / 2, p.y() - pad / 2, pad, pad))
                    for k, p in pts.items())

    def _hit(self, pos):
        # 先判选中区域的手柄：缩放手柄永远优先于"移动"
        sel = next((r for r in self._rois if r['name'] == self._selected), None)
        if sel is not None:
            for corner, box in self._handles(sel['rect']).items():
                if box.adjusted(-HIT_PAD, -HIT_PAD, HIT_PAD, HIT_PAD).contains(pos):
                    return ('resize', sel['name'], corner)
        for roi in reversed(self._rois):
            if self._rect_px(roi['rect']).contains(pos):
                return ('move', roi['name'], None)
        return (None, None, None)

    # ------------------------------------------------------------------
    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor('#14161A'))
        if self._img is None:
            self._paint_idle(p)
            return

        self._img_rect = self._fit_rect()
        img = self._paint_image()
        if img is not None:
            # 已经按物理像素缩好了，这里必须关掉平滑：再让 Qt 做一次双线性，
            # 前面那一步就白算了（缩小后的字边会重新糊上灰边）。
            p.setRenderHint(QPainter.SmoothPixmapTransform, False)
            p.drawImage(QPointF(self._img_rect.x(), self._img_rect.y()), img)

        # ROI 叠加：没选中的用虚线细框，选中的实线粗框 + 手柄
        for roi in self._rois:
            kinds = roi.get('kinds') or []
            # 停用的任务只留一道很淡的虚线，不写标签：它此刻没有在判，
            # 把彩色框和名字都画出来会让人以为"这块正在监测"。
            off = roi.get('enabled') is False
            # 外部可以指定颜色（测试界面按健康度着色：红/琥珀/绿）
            if roi.get('color'):
                color = QColor(roi['color'])
            else:
                color = QColor(KIND_COLORS.get(kinds[0], '#8A8F98') if kinds else '#8A8F98')
            if off:
                color = QColor(color.red(), color.green(), color.blue(), 70)
            sel = (roi['name'] == self._selected)
            pen = QPen(color)
            pen.setWidth(2 if sel else 1)
            pen.setStyle(Qt.SolidLine if sel else Qt.DashLine)
            px = self._rect_px(roi['rect'])
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(px)
            if off:
                continue

            # 名称标签：名字 + 已勾选的判据，过长的截断，避免糊住画面
            text = roi.get('label') or roi['name']
            if kinds:
                text += ' · ' + '+'.join(CHECK_SHORT.get(k, k) for k in kinds)
            if len(text) > 18:
                text = text[:17] + '…'
            p.setFont(QFont(self.font().family(), 8))
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(text) + 10
            tag = QRectF(px.left(), max(self._img_rect.top(), px.top() - 16), tw, 15)
            p.fillRect(tag, color)
            p.setPen(QColor('#FFFFFF'))
            p.drawText(tag, Qt.AlignCenter, text)

            if sel and not self._locked:
                for box in self._handles(roi['rect']).values():
                    p.setPen(QPen(QColor('#1B5FA8'), 1.5))
                    p.setBrush(QBrush(QColor('#FFFFFF')))
                    p.drawRoundedRect(box, 1.5, 1.5)

        # 锁定提示：不说清楚的话，现场只会觉得"框拖不动，软件卡了"
        if self._locked and self._img is not None:
            p.setFont(QFont(self.font().family(), 8))
            fm = p.fontMetrics()
            text = '区域已锁定 · 点工具栏「锁定」解锁'
            tw = fm.horizontalAdvance(text) + 12
            if tw < self.width() - 20:
                box = QRectF(self.width() - tw - 10, self._img_rect.top() + 6, tw, 18)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(20, 22, 26, 190))
                p.drawRoundedRect(box, 4, 4)
                p.setPen(QColor('#E8B04B'))
                p.drawText(box, Qt.AlignCenter, text)

        # 正在绘制的框
        if self._mode == 'create' and self._tmp:
            p.setPen(QPen(QColor('#FFFFFF'), 1, Qt.DashLine))
            p.setBrush(QColor(255, 255, 255, 28))
            p.drawRect(self._rect_px(self._tmp))

        # 拖动 / 缩放时的尺寸提示；框选待命时提示怎么退出
        hint = self._drag_hint
        if not hint and self._armed and self._img is not None:
            hint = '按住鼠标拖拽框出一块区域　（Esc 取消）'
        if hint:
            p.setFont(QFont(self.font().family(), 9))
            fm = p.fontMetrics()
            tw = fm.horizontalAdvance(hint) + 12
            box = QRectF(10, self.height() - 26, tw, 20)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(20, 22, 26, 200))
            p.drawRoundedRect(box, 4, 4)
            p.setPen(QColor('#FFFFFF'))
            p.drawText(box, Qt.AlignCenter, hint)

    def _paint_idle(self, p):
        """空态：正中间摆应用自己的图标，底下一行小字说明当前状态。

        以前这里只有两行提示文字，整块画面是一块死黑；现场看着像"程序挂了"。
        换成应用图标后一眼能确认"这是本程序、只是还没开始采"。
        图标按控件短边现算尺寸（32~132），DPI 缩放后也不会糊。
        """
        side = int(max(32, min(132, min(self.width(), self.height()) * 0.30)))
        pm = idle_pixmap(side)
        cx = self.width() / 2.0
        cy = self.height() / 2.0 - side * 0.12
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if pm is not None and not pm.isNull():
            p.drawPixmap(QPointF(cx - side / 2.0, cy - side / 2.0), pm)
        if self._idle_text:
            p.setPen(QColor('#8B93A1'))
            p.setFont(QFont(self.font().family(), 10))
            box = QRectF(0, cy + side / 2.0 + 8, self.width(), 24)
            p.drawText(box, Qt.AlignHCenter | Qt.AlignTop, self._idle_text)

    # ------------------------------------------------------------------
    def mousePressEvent(self, ev):
        self.setFocus(Qt.MouseFocusReason)
        if ev.button() != Qt.LeftButton or self._img is None or not self._editable \
                or self._locked:
            return
        pos = ev.position()
        kind, name, corner = self._hit(pos)

        if kind in ('resize', 'move'):
            if self._selected != name:
                self._selected = name
                self.roiSelected.emit(name)
            self._mode = kind
            self._active = name
            self._corner = corner
            self._start = self._to_norm(pos)
            self._orig = list(next(r['rect'] for r in self._rois if r['name'] == name))
            self._drag_hint = ''
            self.update()
            return

        # 空白处：只有"框选待命"（点了按钮）或按住 Alt 才新建
        if not (self._armed or (ev.modifiers() & Qt.AltModifier)):
            if self._selected is not None:
                self._selected = None
                self.update()
            return

        p = self._to_norm(pos)
        if p is None:
            return
        self._mode = 'create'
        self._start = p
        self._tmp = [p.x(), p.y(), 0.0, 0.0]
        self.update()

    def mouseMoveEvent(self, ev):
        pos = ev.position()
        if self._mode is None:
            if self._locked:
                # 锁定时连"可拖"光标都不给：光标就是承诺，画了手指就能拖
                self.setCursor(Qt.ArrowCursor)
                return
            if not self._editable:
                return
            if self._armed:
                self.setCursor(Qt.CrossCursor)
                return
            kind, _, corner = self._hit(pos)
            if kind == 'resize':
                self.setCursor(_CURSORS.get(corner, Qt.SizeAllCursor))
            elif kind == 'move':
                self.setCursor(Qt.SizeAllCursor)
            else:
                self.setCursor(Qt.ArrowCursor)     # 空白处就是普通箭头
            return

        cur = self._to_norm(pos)
        if cur is None:
            return

        if self._mode == 'create':
            x1, y1 = self._start.x(), self._start.y()
            x2, y2 = cur.x(), cur.y()
            self._tmp = [min(x1, x2), min(y1, y2), abs(x2 - x1), abs(y2 - y1)]
            self._drag_hint = self._size_text(self._tmp)
            self.update()
            return

        if self._mode == 'move':
            dx = cur.x() - self._start.x()
            dy = cur.y() - self._start.y()
            x, y, w, h = self._orig
            x = min(max(x + dx, 0.0), 1.0 - w)
            y = min(max(y + dy, 0.0), 1.0 - h)
            rect = [x, y, w, h]
            self._apply(self._active, rect)
            self._drag_hint = self._size_text(rect)
            return

        if self._mode == 'resize':
            rect = self._resize_rect(cur, ev.modifiers())
            self._apply(self._active, rect)
            self._drag_hint = self._size_text(rect)

    def _resize_rect(self, cur, modifiers):
        x, y, w, h = self._orig
        fit = self._fit_rect()
        min_w = MIN_PX / max(1.0, fit.width())
        min_h = MIN_PX / max(1.0, fit.height())
        left, top, right, bottom = x, y, x + w, y + h
        c = self._corner or ''

        if 'l' in c:
            left = min(max(cur.x(), 0.0), right - min_w)
        if 'r' in c:
            right = max(min(cur.x(), 1.0), left + min_w)
        if 't' in c:
            top = min(max(cur.y(), 0.0), bottom - min_h)
        if 'b' in c:
            bottom = max(min(cur.y(), 1.0), top + min_h)

        # Shift + 拖角：锁定长宽比（按原区域的比例推另一边）
        if (modifiers & Qt.ShiftModifier) and len(c) == 2 and w > 0 and h > 0:
            ratio = w / h
            nw, nh = right - left, bottom - top
            if nw / max(1e-6, nh) > ratio:
                nh = nw / ratio
            else:
                nw = nh * ratio
            if 'l' in c:
                left = right - nw
            else:
                right = left + nw
            if 't' in c:
                top = bottom - nh
            else:
                bottom = top + nh
            left = max(0.0, left)
            top = max(0.0, top)
            right = min(1.0, right)
            bottom = min(1.0, bottom)

        return [left, top, right - left, bottom - top]

    def _size_text(self, rect):
        canvas = self._canvas_size()
        return '%d × %d 像素' % (int(rect[2] * canvas[0]), int(rect[3] * canvas[1]))

    def _canvas_size(self):
        if self._img is not None:
            return (self._img.width(), self._img.height())
        return (1920, 1080)

    def _apply(self, name, rect):
        rect = [round(min(max(v, 0.0), 1.0), 4) for v in rect]
        for r in self._rois:
            if r['name'] == name:
                r['rect'] = rect
                break
        self.update()

    def mouseReleaseEvent(self, ev):
        if self._mode == 'create' and self._tmp:
            rect = self._tmp
            self._mode = None
            self._tmp = None
            self._drag_hint = ''
            fit = self._fit_rect()
            min_w = MIN_PX / max(1.0, fit.width())
            min_h = MIN_PX / max(1.0, fit.height())
            if rect[2] >= min_w and rect[3] >= min_h:
                self.set_armed(False)        # 框完一次就退出待命，光标回箭头
                self.roiCreated.emit([round(v, 4) for v in rect])
            self.update()
            return

        if self._mode in ('move', 'resize') and self._active:
            roi = next(r for r in self._rois if r['name'] == self._active)
            self.roiChanged.emit(self._active, list(roi['rect']))
        self._mode = None
        self._active = None
        self._corner = None
        self._drag_hint = ''
        self.setCursor(Qt.CrossCursor if self._armed else Qt.ArrowCursor)
        self.update()

    def mouseDoubleClickEvent(self, ev):
        if ev.button() != Qt.LeftButton or not self._editable or self._locked:
            return
        kind, name, _ = self._hit(ev.position())
        if kind in ('move', 'resize') and name:
            self.roiActivated.emit(name)
            return
        super().mouseDoubleClickEvent(ev)

    def keyPressEvent(self, ev):
        key = ev.key()
        if key == Qt.Key_Escape and self._armed:
            self.set_armed(False)
            return
        if key in (Qt.Key_Delete, Qt.Key_Backspace) and self._selected \
                and self._editable and not self._locked:
            self.roiDeleted.emit(self._selected)
            return

        steps = {Qt.Key_Left: (-1, 0), Qt.Key_Right: (1, 0),
                 Qt.Key_Up: (0, -1), Qt.Key_Down: (0, 1)}
        if key in steps and self._selected and self._editable and not self._locked:
            rect = next((list(r['rect']) for r in self._rois
                         if r['name'] == self._selected), None)
            if rect is None:
                return
            fit = self._fit_rect()
            n = 10 if (ev.modifiers() & Qt.ShiftModifier) else 1
            dx = steps[key][0] * n / max(1.0, fit.width())
            dy = steps[key][1] * n / max(1.0, fit.height())
            x = min(max(rect[0] + dx, 0.0), 1.0 - rect[2])
            y = min(max(rect[1] + dy, 0.0), 1.0 - rect[3])
            rect = [x, y, rect[2], rect[3]]
            self._apply(self._selected, rect)
            self.roiChanged.emit(self._selected, list(rect))
            return

        super().keyPressEvent(ev)
