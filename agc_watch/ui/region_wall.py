# -*- coding: utf-8 -*-
"""区域分屏视图：桌面上框了几块，就摆几块原生画面，一块一小窗。

它解决的是"桌面框选到底算采集还是算任务"这个一直别扭的地方
------------------------------------------------------------------
以前（V8）：先把框的几块自上而下拼成一张画布，再在画面上让用户框任务框。
于是软件里看到的是一张拼接长图，任务框还要在拼接图上二次框选——
桌面上明明已经框过了，进来还得再框一遍，而且拼图里窄块的右侧还有补底色。

现在（V9）：**桌面上框的每一块区域本身就是一个任务**。采集帧是整屏原帧，
这块区域的整屏坐标同时就是它的任务框；软件里按区域分屏显示，
每块小窗自己裁自己那块——只出现框选的画面，别的软件一点都不进画面。

它和"分块放大"（zoom_wall）的区别
----------------------------------
* 分屏：默认视图，一块区域一格，画面**原样**（等比塞进格子，不做夸张放大），
  用来看"这几块现在都怎么样"；布局按区域数量自动排，像监控分屏。
* 分块放大：可选的细看视图，把某块放大到能数清秒位，卡片带判据细节，
  用来核对"这块到底糊没糊、框没框错"。

同一个帧源、同一份判定结果，切换不重启采集，也不影响判定。

画法说明（为什么不用子控件）
----------------------------
每块画面要"自己裁 + 自己缩放"，如果用子控件，Qt 的布局管理会在每次
resize 时逐个子控件重算几何，块一多就跳一下；这里整块画布一次
paintEvent 画完，网格按可用区算出来，缩放结果按 (帧, 尺寸) 缓存，
滚动/选中/换帧都不会重复缩放。
"""

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QSizePolicy, QWidget

from . import STATE_STYLE

_FRAME_MS = 130        # 画面刷新节流，和分块放大一致（约 7fps，看状态够用）
_GAP = 6               # 格与格之间的缝
_ROUND = 8             # 圆角
_MIN_CELL_W = 120      # 格子最小宽，再小就减少列数
_MIN_CELL_H = 90


class RegionWall(QWidget):
    """按区域分屏显示整屏帧里的那几块，每块是一个任务。"""

    picked = Signal(str)        # 单击某块 → 选中任务
    activated = Signal(str)     # 双击某块 → 打开配置

    def __init__(self, parent=None):
        super(RegionWall, self).__init__(parent)
        self._tasks = []            # [{id, name, rect, enabled, ...}]
        self._verdicts = {}
        self._frame = QImage()      # 整屏原帧
        self._crops = {}            # tid -> 这块区域裁出来的 QImage
        self._scaled = {}           # (tid, w, h) -> 已缩放好的 QImage
        self._cells = {}            # tid -> QRectF（本次绘制的格子，供点击命中）
        self._selected = ''
        self._press = ''
        self._press_pos = None
        self._moved = False
        self.setMinimumHeight(120)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)
        self.setToolTip('单击选中这个任务，双击打开它的配置')

        self._timer = QTimer(self)
        self._timer.setInterval(_FRAME_MS)
        self._timer.timeout.connect(self._push_frame)

    # ------------------------------------------------------------------
    # 外部接口（与 ZoomWall 同名，主窗口不用写两套）
    # ------------------------------------------------------------------
    def set_tasks(self, tasks):
        """按配置更新卡片；只保留带 rect 的任务，顺序跟着配置走。"""
        shown = []
        for t in tasks or []:
            if not isinstance(t, dict) or not t.get('id'):
                continue
            if not t.get('rect'):
                continue
            shown.append(t)
        same = (len(shown) == len(self._tasks)
                and all(a.get('id') == b.get('id')
                        and a.get('rect') == b.get('rect')
                        for a, b in zip(shown, self._tasks)))
        self._tasks = shown
        if not same:
            self._crops, self._scaled = {}, {}
            self._recrop()
        self.update()

    def set_verdicts(self, verdicts):
        self._verdicts = dict(verdicts or {})
        self.update()

    def set_frame(self, img):
        if img is None or img.isNull():
            return
        self._frame = img
        self._recrop()
        if not self._timer.isActive():
            self._timer.start()

    def push_now(self, img):
        """立刻刷一帧（切到这个视图时用，别等节流）。"""
        if img is None or img.isNull():
            return
        self._frame = img
        self._recrop()
        self.update()

    def clear(self):
        """停止监测后清屏：留着最后一帧会让人以为"还在采"。"""
        self._frame = QImage()
        self._crops, self._scaled = {}, {}
        self.update()

    def set_selected(self, tid):
        tid = tid or ''
        if tid != self._selected:
            self._selected = tid
            self.update()

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _recrop(self):
        """整屏帧里按每块区域的坐标裁出自己那块（纯切片，不缩放）。"""
        img = self._frame
        w, h = img.width(), img.height()
        if img.isNull() or w < 2 or h < 2:
            self._crops = {}
            self._scaled = {}
            return
        crops = {}
        for t in self._tasks:
            r = t.get('rect') or [0, 0, 0, 0]
            x = int(round(r[0] * w))
            y = int(round(r[1] * h))
            cw = max(1, int(round(r[2] * w)))
            ch = max(1, int(round(r[3] * h)))
            x = max(0, min(x, w - 1))
            y = max(0, min(y, h - 1))
            crops[t['id']] = img.copy(x, y, max(1, min(cw, w - x)),
                                      max(1, min(ch, h - y)))
        self._crops = crops
        self._scaled = {}

    def _push_frame(self):
        # 帧已经裁好了，节流只需要重绘（缩放按尺寸缓存，不会重复算）
        self.update()

    def _aspects(self):
        """每块区域的宽高比（用它自己的裁块算，没有帧就给 16:9）。"""
        out = []
        for t in self._tasks:
            im = self._crops.get(t['id'])
            if im is not None and not im.isNull() and im.height() > 0:
                out.append(max(0.15, im.width() / float(im.height())))
            else:
                out.append(16.0 / 9.0)
        return out

    def _grid(self, n, avail):
        """选列数：让"总显示面积"最大的那个方案胜出。

        为什么要算而不是写死 2 列：区域形状差别很大——两条告警栏是宽扁的，
        两块并排最省地方；两块竖长的时间列反而上下叠更好。按每块实际
        宽高比去比面积，比"n<=4 就用 2 列"这种规则贴合现场得多。
        """
        if n <= 0:
            return 1, 1
        aw, ah = max(1.0, avail.width()), max(1.0, avail.height())
        ratios = self._aspects() or [16.0 / 9.0]

        best, best_score = 1, -1.0
        for cols in range(1, min(n, 4) + 1):
            rows = (n + cols - 1) // cols
            cw = (aw - _GAP * (cols - 1)) / float(cols)
            ch = (ah - _GAP * (rows - 1)) / float(rows)
            if cw < _MIN_CELL_W or ch < _MIN_CELL_H:
                continue
            score = 0.0
            for a in ratios:
                ih = min(cw / a, ch)      # 等比塞进格子后的高度
                score += ih * ih * a      # 与真实显示面积成正比
            if score > best_score:
                best, best_score = cols, score
        rows = (n + best - 1) // best
        return best, rows

    def _cell_rects(self):
        """算出每块的格子（网格顺序 = 配置顺序），绘制与点击命中共用。

        行高不是均分的：一行里如果都是宽扁的条，它用不了那么高，多出来的
        高度给同一页里"需要更高"的行。否则宽条那格上下全是大片黑边，
        看着像没画面——实际是格子给了它用不上的高度。
        """
        n = len(self._tasks)
        rect = QRectF(self.rect())
        if n <= 0:
            return {}
        cols, rows = self._grid(n, rect)
        cw = (rect.width() - _GAP * (cols - 1)) / float(cols)
        ratios = self._aspects()

        # 每行"够用"的高度 = 这一行里最挑高的那块，再整体放大到铺满可用高度
        needs = []
        for r in range(rows):
            idx = range(r * cols, min(n, (r + 1) * cols))
            needs.append(max(cw / ratios[i] for i in idx) if idx else _MIN_CELL_H)
        avail = max(1.0, rect.height() - _GAP * (rows - 1))
        k = avail / max(1.0, sum(needs))
        heights = []
        for h in needs:
            heights.append(max(_MIN_CELL_H, h * k))
        # 抬过最小高之后可能超出可用高度，按比例收回来
        over = sum(heights) - avail
        if over > 0:
            shrink = avail / sum(heights)
            heights = [h * shrink for h in heights]

        out, y = {}, rect.top()
        for i, t in enumerate(self._tasks):
            r, c = divmod(i, cols)
            out[t['id']] = QRectF(rect.left() + c * (cw + _GAP), y, cw,
                                  heights[r])
            if c == cols - 1 or i == n - 1:
                y += heights[r] + _GAP
        return out

    # ------------------------------------------------------------------
    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        cells = self._cell_rects()
        self._cells = cells

        if not self._tasks:
            p.setPen(QColor('#9CA3AF'))
            p.setFont(QFont(self.font().family(), 10))
            p.drawText(self.rect(), Qt.AlignCenter,
                       '还没有框区域。点右侧「添加区域…」，在屏幕上连续拖出要监视的几块，'
                       '框几块这里就有几块。')
            return

        for t in self._tasks:
            cell = cells.get(t['id'])
            if cell is None or cell.width() < 8 or cell.height() < 8:
                continue
            self._paint_one(p, t, cell, t['id'] == self._selected)

    def _paint_one(self, p, t, cell, selected):
        on = bool(t.get('enabled', True))
        v = self._verdicts.get(t['id']) or {}
        bad = (v.get('healthy') is False)

        # 外框：异常红、选中蓝、其余深灰。形状先算好，边框最后画——
        # 画面是等比铺满格子的，先画边框会被图盖掉，看起来像"没有分隔"。
        if bad:
            edge, width = QColor('#D24B4A'), 2.0
        elif selected:
            edge, width = QColor('#1B5FA8'), 2.0
        else:
            edge, width = QColor('#2A2F36'), 1.0
        r = cell.adjusted(width / 2.0, width / 2.0, -width / 2.0, -width / 2.0)
        path = QPainterPath()
        path.addRoundedRect(r, _ROUND, _ROUND)

        p.save()
        p.setPen(Qt.NoPen)
        p.setBrush(QColor('#0E1013'))
        p.drawPath(path)

        crop = self._crops.get(t['id'])
        if crop is None or crop.isNull():
            p.setPen(QColor('#6B7280'))
            p.setFont(QFont(self.font().family(), 9))
            p.drawText(r, Qt.AlignCenter, '等待画面…')
            p.restore()
            self._paint_tags(p, t, r, on, v, bad)
            p.setPen(QPen(edge, width))
            p.setBrush(Qt.NoBrush)
            p.drawPath(path)
            return

        # 等比塞进格子，居中；不拉伸变形（变形会让"框歪了"失真）
        iw, ih = crop.width(), crop.height()
        k = min(r.width() / float(iw), r.height() / float(ih))
        tw, th = max(1, int(iw * k)), max(1, int(ih * k))
        key = (t['id'], tw, th)
        scaled = self._scaled.get(key)
        if scaled is None:
            scaled = crop.scaled(tw, th, Qt.IgnoreAspectRatio,
                                 Qt.SmoothTransformation)
            # 只留最近一轮的尺寸，避免缩放缓存随窗口拉伸无限涨
            if len(self._scaled) > 64:
                self._scaled.clear()
            self._scaled[key] = scaled
        dst = QRectF(r.center().x() - tw / 2.0, r.center().y() - th / 2.0,
                     tw, th)
        p.setClipPath(path)          # 圆角裁一下，四角不会露出方角
        p.setOpacity(0.42 if not on else 1.0)
        p.drawImage(QPointF(dst.x(), dst.y()), scaled)
        p.restore()

        self._paint_tags(p, t, r, on, v, bad)
        p.setPen(QPen(edge, width))
        p.setBrush(Qt.NoBrush)
        p.drawPath(path)

    def _paint_tags(self, p, t, r, on, v, bad):
        """名称与状态压在画面上，不再占一条标题栏——格子就这么大，留白给画面。"""
        name = t.get('name') or t.get('id') or ''
        p.setFont(QFont(self.font().family(), 8))
        fm = p.fontMetrics()

        state = v.get('state')
        text, color = STATE_STYLE.get(state, (state or '未采样', '#8A8F98'))
        if not on:
            text, color = '已停用', '#8A8F98'
        elif v.get('label'):
            text = v['label']
        if len(text) > 6:
            text = text[:5] + '…'
        tw = min(72, fm.horizontalAdvance(text) + 12)
        tag = QRectF(r.right() - 6 - tw, r.top() + 5, tw, 15)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(tag, 7, 7)
        p.setPen(QColor('#FFFFFF'))
        p.drawText(tag, Qt.AlignCenter, text)

        nw = max(30.0, r.width() - tw - 18)
        nm = QRectF(r.left() + 7, r.top() + 5, nw, 15)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(14, 16, 19, 165))
        p.drawRoundedRect(nm, 4, 4)
        p.setPen(QColor('#E8ECF2'))
        p.drawText(nm, Qt.AlignLeft | Qt.AlignVCenter,
                   fm.elidedText(name, Qt.ElideRight, int(nm.width() - 8)))

    # ------------------------------------------------------------------
    def mousePressEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return super(RegionWall, self).mousePressEvent(ev)
        tid = self._hit(ev.position())
        if tid:
            self._press, self._moved = tid, False
            self._press_pos = ev.position()
            self.picked.emit(tid)
        else:
            self._press = ''
        super(RegionWall, self).mousePressEvent(ev)

    def mouseMoveEvent(self, ev):
        if self._press and self._press_pos is not None:
            d = ev.position() - self._press_pos
            if abs(d.x()) + abs(d.y()) > 4:
                self._moved = True
        super(RegionWall, self).mouseMoveEvent(ev)

    def mouseReleaseEvent(self, ev):
        self._press, self._press_pos = '', None
        super(RegionWall, self).mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        tid = self._hit(ev.position())
        if tid:
            self.activated.emit(tid)
        super(RegionWall, self).mouseDoubleClickEvent(ev)

    def _hit(self, pos):
        for tid, cell in (self._cells or {}).items():
            if cell.contains(pos):
                return tid
        return ''
