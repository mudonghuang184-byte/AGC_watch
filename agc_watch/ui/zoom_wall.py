# -*- coding: utf-8 -*-
"""分块放大视图：不给你看整块屏幕，只把框出来的每块画面放大摆一排。

为什么要有这个界面：
    现场真正的判据都落在很小的控件上——压板那一条、时钟秒位那一行、告警条那几个字。
    主界面把整幅画面缩到千把像素宽之后，这些区域只剩几十个像素，值班的人根本看不清
    "到底现在是投入还是退出"，只能靠任务行上的徽标。可一旦徽标和画面说法不一致，
    就没法当场判断是不是框错了、是不是画面糊了。
    这个视图把每个 ROI 从当前帧裁出来，按卡片放大显示，状态写在卡片头上，
    异常整卡描红——一眼扫过去就能看出哪块不对，双击还能直接进配置。

和主界面的关系：
    同一个帧源、同一份判定结果，只是一个"看全貌"，一个"看细节"。
    切换不重启采集，也不影响判定，纯粹换个看法。
"""

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import (QGridLayout, QLabel, QScrollArea,
                               QSizePolicy, QWidget)

from ..config import checks_on
from . import CHECK_SHORT, KIND_COLORS, STATE_STYLE
from .imaging import scale_image

_FRAME_MS = 130          # 画面刷新节流：卡片要缩放绘制，按 30fps 刷会白烧 CPU
_HEAD_H = 24             # 卡片顶部名称条
_FOOT_H = 26             # 卡片底部说明条
_MIN_H = 104
_MAX_H = 960


class ZoomCard(QWidget):
    """一块放大显示的监测区域。"""

    picked = Signal(str)
    activated = Signal(str)

    def __init__(self, tid, parent=None):
        super(ZoomCard, self).__init__(parent)
        self.tid = tid
        self._task = {}
        self._verdict = None
        self._frame = QImage()
        self._crop_cache = QImage()      # 按 rect 裁好的块，帧更新时算一次
        self._disp = None                # 已缩放好的显示图（每帧按卡片像素算一次）
        self._disp_key = None
        self._selected = False
        self.setMinimumHeight(_MIN_H)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip('单击选中，双击打开这个区域的配置')

    # ------------------------------------------------------------------
    def set_task(self, task):
        changed = (task or {}).get('rect') != (self._task or {}).get('rect')
        self._task = task or {}
        if changed:
            self._crop_cache = self._crop()
            self._disp, self._disp_key = None, None
        self.setToolTip('「%s」单击选中，双击打开配置'
                        % (self._task.get('name') or self.tid))

    def set_verdict(self, v):
        self._verdict = v
        self.update()

    def set_frame(self, img):
        self._frame = img
        self._crop_cache = self._crop()
        self._disp, self._disp_key = None, None
        self.update()

    def set_selected(self, on):
        on = bool(on)
        if on != self._selected:
            self._selected = on
            self.update()

    # ------------------------------------------------------------------
    def _crop(self):
        """从当前帧按 0~1 比例裁出这块区域。

        只在这一帧更新时算一次并缓存，paintEvent 直接画缓存——
        否则每张卡每次重绘都 copy 一次整帧里的一块，卡片一多就是白烧内存。
        """
        img = self._frame
        if img is None or img.isNull():
            return QImage()
        rect = self._task.get('rect') or [0, 0, 0, 0]
        w, h = img.width(), img.height()
        x = int(round(rect[0] * w))
        y = int(round(rect[1] * h))
        cw = max(1, int(round(rect[2] * w)))
        ch = max(1, int(round(rect[3] * h)))
        x = max(0, min(x, w - 1))
        y = max(0, min(y, h - 1))
        cw = min(cw, w - x)
        ch = min(ch, h - y)
        return img.copy(x, y, cw, ch)

    def _display(self, crop, lw, lh):
        """把裁出来的小块按卡片上的实际像素缩好（缓存）。

        这里最需要高质量放大：ROI 在原始画面里可能只有几十像素宽，卡片上要放大
        好几倍，双线性插值会让笔画糊成一团，而值班恰恰是要看清那几个字。
        """
        dpr = float(self.devicePixelRatioF() or 1.0)
        tw = max(1, int(round(lw * dpr)))
        th = max(1, int(round(lh * dpr)))
        key = (crop.cacheKey(), tw, th)
        if self._disp is not None and self._disp_key == key:
            return self._disp
        img = scale_image(crop, tw, th)
        if img is not None:
            if img is crop:
                img = img.copy()
            img.setDevicePixelRatio(dpr)
        self._disp, self._disp_key = img, key
        return img

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)

        enabled = bool(self._task.get('enabled', True))
        v = self._verdict or {}
        healthy = v.get('healthy')
        bad = (healthy is False)
        unknown = (healthy is None and enabled and bool(v))

        # 外框：异常红、选中蓝、待判琥珀、正常深灰
        if bad:
            edge = QColor('#D24B4A')
            width = 2.2
        elif self._selected:
            edge = QColor('#1B5FA8')
            width = 2.2
        elif unknown:
            edge = QColor('#C99A2E')
            width = 1.2
        else:
            edge = QColor('#2A2F36')
            width = 1.0

        p.setPen(QPen(edge, width))
        p.setBrush(QColor('#0E1013'))
        p.drawRoundedRect(r, 8, 8)

        # ---- 图片区 ----
        inner = QRectF(r.left() + 1, r.top() + _HEAD_H,
                       r.width() - 2, max(1.0, r.height() - _HEAD_H - _FOOT_H))
        crop = self._crop_cache
        if not crop.isNull() and crop.width() > 2 and crop.height() > 2:
            p.setOpacity(0.45 if not enabled else 1.0)
            k = min(inner.width() / crop.width(), inner.height() / crop.height())
            tw = max(1, int(crop.width() * k))
            th = max(1, int(crop.height() * k))
            dst = QRectF(inner.center().x() - tw / 2.0,
                         inner.center().y() - th / 2.0, tw, th)
            img = self._display(crop, tw, th)
            if img is not None:
                p.setRenderHint(QPainter.SmoothPixmapTransform, False)
                p.drawImage(QPointF(dst.x(), dst.y()), img)
            p.setOpacity(1.0)
            # 放大倍率：告诉用户"这块在原始画面里其实只有几十像素宽"
            ratio = (tw / float(crop.width())) if crop.width() else 0.0
            if ratio >= 1.5:
                p.setFont(QFont(self.font().family(), 8))
                p.setPen(QColor('#7C8794'))
                p.drawText(QRectF(inner.left() + 6, inner.bottom() - 15,
                                  inner.width() - 12, 14),
                           Qt.AlignRight | Qt.AlignVCenter,
                           '×%.1f 放大' % ratio)
        else:
            p.setPen(QColor('#6B7280'))
            p.setFont(QFont(self.font().family(), 9))
            p.drawText(inner, Qt.AlignCenter,
                       '还没有画面（点"开始监测"后这里会显示放大的区域）')

        # ---- 顶部：名称 + 判据色块 + 状态 ----
        p.setFont(QFont(self.font().family(), 9, QFont.DemiBold))
        p.setPen(QColor('#E8ECF2'))
        name = self._task.get('name') or self.tid
        fm = p.fontMetrics()
        head = QRectF(r.left() + 10, r.top() + 4,
                      max(20.0, r.width() - 110), _HEAD_H - 8)
        p.drawText(head, Qt.AlignLeft | Qt.AlignVCenter,
                   fm.elidedText(name, Qt.ElideRight, int(head.width())))

        # 判据小圆点（按判据类型着色，和主界面一致）
        kinds = checks_on(self._task)
        dot_x = r.right() - 96
        for i, kind in enumerate(kinds[:3]):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(KIND_COLORS.get(kind, '#8A8F98')))
            p.drawEllipse(QRectF(dot_x + i * 11, r.top() + 10, 7, 7))

        # 状态胶囊（文字截短，避免压住名称和判据点）
        state = v.get('state')
        text, color = STATE_STYLE.get(state, (state or '未采样', '#8A8F98'))
        if not enabled:
            text, color = '已停用', '#8A8F98'
        elif v.get('label'):
            text = v['label']
        if len(text) > 7:
            text = text[:6] + '…'
        p.setFont(QFont(self.font().family(), 8))
        fm8 = p.fontMetrics()
        tw = min(84, fm8.horizontalAdvance(text) + 12)
        tag = QRectF(r.right() - 8 - tw, r.top() + 5, tw, 15)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(color))
        p.drawRoundedRect(tag, 7, 7)
        p.setPen(QColor('#FFFFFF'))
        p.drawText(tag, Qt.AlignCenter, text)

        # ---- 底部：判据摘要 / 实时说明 ----
        foot = QRectF(r.left() + 10, r.bottom() - _FOOT_H + 2,
                      r.width() - 20, _FOOT_H - 6)
        detail = (v.get('detail') or '').strip()
        if not detail:
            detail = self._scope_line() or '等待采样…'
        p.setFont(QFont(self.font().family(), 8))
        fmf = p.fontMetrics()
        p.setPen(QColor('#B3261E') if bad else QColor('#8B93A1'))
        p.drawText(foot, Qt.AlignLeft | Qt.AlignVCenter,
                   fmf.elidedText(detail, Qt.ElideRight, int(foot.width())))

    def _scope_line(self):
        kinds = checks_on(self._task)
        if not kinds:
            return '未勾选监测项'
        return '　'.join(CHECK_SHORT.get(k, k) for k in kinds)

    # ------------------------------------------------------------------
    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.picked.emit(self.tid)
        super(ZoomCard, self).mousePressEvent(ev)

    def mouseDoubleClickEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.activated.emit(self.tid)
            return
        super(ZoomCard, self).mouseDoubleClickEvent(ev)


class ZoomWall(QScrollArea):
    """卡片墙：按列数排布，可调卡片大小、只看异常、隐藏停用。"""

    picked = Signal(str)
    configure = Signal(str)

    def __init__(self, parent=None):
        super(ZoomWall, self).__init__(parent)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setStyleSheet('QScrollArea{background:#F5F6F8;border:0;}')

        self._host = QWidget()
        self._host.setStyleSheet('background:#F5F6F8;')
        self._grid = QGridLayout(self._host)
        self._grid.setContentsMargins(8, 8, 8, 8)
        self._grid.setSpacing(8)
        self.setWidget(self._host)

        self._cards = {}
        self._order = []
        self._frame = QImage()
        self._verdicts = {}
        self._selected = None
        self._cols = 2
        self._zoom = 1.0
        self._only_bad = False
        self._hide_off = False
        self._last_w = 0

        self._tip = QLabel('还没有框选区域。回到"总览"视图，点"框选新任务"在画面上拖一块出来。')
        self._tip.setObjectName('hint')
        self._tip.setAlignment(Qt.AlignCenter)
        self._tip.setWordWrap(True)
        self._grid.addWidget(self._tip, 0, 0)

        self._frame_timer = QTimer(self)
        self._frame_timer.setSingleShot(True)
        self._frame_timer.timeout.connect(self._push_frame)

    # ------------------------------------------------------------------
    def set_columns(self, n):
        n = max(1, min(4, int(n)))
        if n == self._cols:
            return
        self._cols = n
        self._relayout()

    def columns(self):
        return self._cols

    def set_zoom(self, factor):
        factor = max(0.5, min(2.0, float(factor)))
        if abs(factor - self._zoom) < 0.01:
            return
        self._zoom = factor
        self._relayout()

    def zoom(self):
        return self._zoom

    def set_filters(self, only_bad=None, hide_off=None):
        if only_bad is not None:
            self._only_bad = bool(only_bad)
        if hide_off is not None:
            self._hide_off = bool(hide_off)
        self._relayout()

    # ------------------------------------------------------------------
    def set_tasks(self, tasks):
        """按配置增删卡片；同一 tid 复用，保证选中态与滚动位置不跳。"""
        wanted = []
        for t in tasks or []:
            tid = t.get('id')
            if not tid:
                continue
            card = self._cards.get(tid)
            if card is None:
                card = ZoomCard(tid, self._host)
                card.picked.connect(self.picked)
                card.activated.connect(self.configure)
                self._cards[tid] = card
            card.set_task(t)
            card.set_verdict(self._verdicts.get(tid))
            card.set_frame(self._frame)
            wanted.append(tid)

        for tid in list(self._cards):
            if tid not in wanted:
                card = self._cards.pop(tid)
                self._grid.removeWidget(card)
                card.setParent(None)
                card.deleteLater()
        self._order = wanted
        self._relayout()

    def set_frame(self, img):
        """画面来了先存着，按 _FRAME_MS 节流推给卡片。

        每个卡片都要等比缩放绘制自己的裁剪块，30fps 全量重绘会让值班机
        风扇转起来；130ms 一次（约 7fps）看状态完全够，而且不抢判定线程。
        """
        self._frame = img
        if not self._frame_timer.isActive():
            self._frame_timer.start(_FRAME_MS)

    def _push_frame(self):
        for card in self._cards.values():
            card.set_frame(self._frame)

    def push_now(self, img):
        """立刻推一帧（切页时用，避免等节流间隔出现一片空白）。"""
        if img is None:
            return
        self._frame = img
        self._push_frame()

    def clear(self):
        """停止监测后清屏：卡片回到"还没有画面"，不留最后一帧残影。"""
        self._frame = None
        self._push_frame()

    def set_verdicts(self, verdicts):
        self._verdicts = dict(verdicts or {})
        for tid, card in self._cards.items():
            card.set_verdict(self._verdicts.get(tid))

    def set_selected(self, tid):
        self._selected = tid
        for t, card in self._cards.items():
            card.set_selected(t == tid)

    # ------------------------------------------------------------------
    def _visible(self):
        out = []
        for tid in self._order:
            card = self._cards.get(tid)
            if card is None:
                continue
            task = card._task
            if self._hide_off and not task.get('enabled', True):
                continue
            if self._only_bad:
                v = self._verdicts.get(tid) or {}
                if v.get('healthy') is not False:
                    continue
            out.append(tid)
        return out

    def _card_height(self, cw):
        """卡片高度：默认 100% 时两列刚好铺满一屏高，拖动"大小"再继续放大。"""
        h = cw * 0.46 * self._zoom
        if self._cols >= 2:
            h = min(h, (self.viewport().height() - 24) / 2.0)
        return int(max(_MIN_H, min(_MAX_H, h)))

    def _relayout(self):
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None and w is not self._tip:
                w.setParent(self._host)

        vis = self._visible()
        if not vis:
            self._tip.setText(
                '没有可显示的区域（可能都被"只看异常 / 隐藏停用"过滤掉了）。'
                if self._order else
                '还没有框选区域。回到"总览"视图，点"框选新任务"在画面上拖一块出来。')
            self._tip.setVisible(True)
            self._grid.addWidget(self._tip, 0, 0)
            self._grid.setColumnStretch(0, 1)
            return

        self._tip.setVisible(False)
        vw = max(320, self.viewport().width())
        gap = self._grid.spacing()
        m = self._grid.contentsMargins()
        cw = max(140, (vw - m.left() - m.right() - gap * (self._cols - 1)) // self._cols)
        h = self._card_height(cw)

        for i, tid in enumerate(vis):
            card = self._cards[tid]
            self._grid.addWidget(card, i // self._cols, i % self._cols)
            card.setFixedHeight(h)
        # 先把所有列的比例归零再重设：从 2 列切到 1 列时，旧的第 1 列
        # 虽然已经没有卡片，但 stretch 还留着，会把卡片挤成半宽。
        for c in range(4):
            self._grid.setColumnStretch(c, 0)
        for c in range(self._cols):
            self._grid.setColumnStretch(c, 1)

    def resizeEvent(self, ev):
        super(ZoomWall, self).resizeEvent(ev)
        if abs(self.viewport().width() - self._last_w) >= 8:
            self._last_w = self.viewport().width()
            self._relayout()
