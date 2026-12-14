# -*- coding: utf-8 -*-
"""报警截图：把每次异常存下来的现场画面集中看、集中删。

为什么单独开一个窗口：
异常截图是事后追责与复盘的第一手证据（"压板到底是几点退的""画面上到底写了什么"），
但之前只能从日志行双击一张张翻，或者去文件夹里按文件名猜。这个窗口按时间倒序铺成
缩略图墙，一眼能看到"最近报了几次、每次画面什么样"。

删除走系统回收站（Windows），不是直接抹掉：现场证据误删了还能捞回来。
"""

import os
import time

from PySide6.QtCore import QFile, QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout,
                               QLabel, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QVBoxLayout)

from . import QSS
from ..evidence import EvidenceError, checked_dir, checked_shot, managed_shots

THUMB = QSize(176, 99)


def _to_trash(paths):
    """只送系统回收站，任一失败即停止，不退回永久删除。"""
    return all(QFile(path).moveToTrash() for path in paths)


def _human_size(n):
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return ('%.0f %s' % (n, unit)) if unit == 'B' else ('%.1f %s' % (n, unit))
        n /= 1024.0


class ShotsDialog(QDialog):
    """报警截图墙：按时间倒序列出 events 目录里的图，可打开、可删除。"""

    deleted = Signal(int)          # 删掉几张，主界面据此刷新提示

    def __init__(self, store, tasks=None, parent=None):
        super(ShotsDialog, self).__init__(parent)
        self.store = store
        self.tasks = tasks or []
        self._names = dict((t.get('id'), t.get('name') or t.get('id'))
                           for t in self.tasks)
        self.setWindowTitle('报警截图 · AGC 盯屏守护')
        self.setStyleSheet(QSS)
        self.setMinimumSize(760, 520)
        self.resize(880, 600)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 10)
        lay.setSpacing(8)

        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel('报警截图')
        title.setStyleSheet('font-size:15px;font-weight:600;color:#1F2430;')
        head.addWidget(title)
        self.lbl_info = QLabel('')
        self.lbl_info.setObjectName('hint')
        head.addWidget(self.lbl_info, 1)
        lay.addLayout(head)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_refresh = QPushButton('刷新')
        self.btn_refresh.clicked.connect(self.reload)
        bar.addWidget(self.btn_refresh)
        self.btn_open = QPushButton('打开选中')
        self.btn_open.clicked.connect(self._open_selected)
        bar.addWidget(self.btn_open)
        self.btn_dir = QPushButton('打开文件夹')
        self.btn_dir.clicked.connect(self._open_dir)
        bar.addWidget(self.btn_dir)
        bar.addStretch(1)
        self.btn_del = QPushButton('删除选中')
        self.btn_del.setObjectName('danger')
        self.btn_del.setToolTip('删除到 Windows 回收站，误删可以恢复')
        self.btn_del.clicked.connect(self._delete_selected)
        bar.addWidget(self.btn_del)
        lay.addLayout(bar)

        self.list = QListWidget()
        self.list.setViewMode(QListWidget.IconMode)
        self.list.setResizeMode(QListWidget.Adjust)
        self.list.setFlow(QListWidget.LeftToRight)
        self.list.setWrapping(True)
        self.list.setMovement(QListWidget.Static)
        self.list.setIconSize(THUMB)
        self.list.setGridSize(QSize(THUMB.width() + 22, THUMB.height() + 56))
        self.list.setSpacing(6)
        self.list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.list.itemDoubleClicked.connect(lambda _it: self._open_selected())
        self.list.itemSelectionChanged.connect(self._sync_buttons)
        lay.addWidget(self.list, 1)

        self.lbl_hint = QLabel('这里只列出受管截图。旧图不会自动迁移或删除，'
                               '未列出的旧图可从原日志双击查看。删除选中项需确认后送入回收站。')
        self.lbl_hint.setObjectName('hint')
        self.lbl_hint.setWordWrap(True)
        lay.addWidget(self.lbl_hint)

        self.reload()

    # ------------------------------------------------------------------
    def _dir(self):
        return checked_dir(self.store.snap_dir)

    def _files(self):
        return sorted(((os.path.getmtime(p), p) for p in managed_shots(self._dir())),
                      reverse=True)

    def _task_of(self, path):
        name = os.path.basename(path)
        body = os.path.splitext(name)[0]
        prefix = ''
        if body.startswith('TB_'):          # 功能测试台存的图，和正式报警分开标
            prefix = '测试台 · '
            body = body[3:]
        # 日期、时间、agc、目录标记、轮次之后是任务 ID，ID 本身可以有下划线。
        tag = body.split('_', 5)[-1]
        return prefix + self._names.get(tag, tag or '事件')

    def reload(self):
        sel = self._selected_paths()
        self.list.clear()
        try:
            files = self._files()
            directory = self._dir()
        except (EvidenceError, OSError) as exc:
            self.lbl_info.setText(str(exc) if isinstance(exc, EvidenceError)
                                  else '读取截图目录失败，请检查权限后刷新')
            self.btn_dir.setEnabled(False)
            self._sync_buttons()
            return
        self.btn_dir.setEnabled(True)
        total = 0
        for mtime, path in files:
            try:
                path = checked_shot(path, directory, managed_only=True)
                total += os.path.getsize(path)
            except (EvidenceError, OSError):
                self.lbl_info.setText('截图已变动，请检查截图目录后刷新')
                self._sync_buttons()
                return
            reader = QImageReader(path)
            reader.setAutoTransform(True)
            reader.setScaledSize(THUMB)
            img = reader.read()
            icon = QIcon(QPixmap.fromImage(img)) if not img.isNull() else QIcon()
            when = time.strftime('%m-%d %H:%M:%S', time.localtime(mtime))
            item = QListWidgetItem('%s\n%s' % (when, self._task_of(path)))
            item.setIcon(icon)
            item.setData(Qt.UserRole, path)
            item.setToolTip('%s\n%s\n%s' % (path, when, self._task_of(path)))
            item.setTextAlignment(Qt.AlignHCenter | Qt.AlignTop)
            self.list.addItem(item)
            if path in sel:
                item.setSelected(True)

        n = len(files)
        if n:
            self.lbl_info.setText('共 %d 张，占用 %s　·　%s'
                                  % (n, _human_size(total), directory))
        else:
            self.lbl_info.setText('还没有受管截图　·　%s' % directory)
        self._sync_buttons()

    def _selected_paths(self):
        if not hasattr(self, 'list'):
            return []
        return [it.data(Qt.UserRole) for it in self.list.selectedItems()]

    def _sync_buttons(self):
        n = len(self._selected_paths())
        self.btn_open.setEnabled(n > 0)
        self.btn_del.setEnabled(n > 0)
        self.btn_del.setText('删除选中（%d）' % n if n else '删除选中')

    # ------------------------------------------------------------------
    def _open_selected(self):
        paths = self._selected_paths()
        if not paths:
            return
        try:
            os.startfile(checked_shot(paths[0], self._dir(), managed_only=True))
        except EvidenceError as exc:
            QMessageBox.warning(self, '打不开截图', str(exc))
        except OSError:
            QMessageBox.warning(self, '打不开截图', '请刷新后重试，并检查本机看图程序')

    def _open_dir(self):
        try:
            d = self._dir()
            if not os.path.isdir(d):
                QMessageBox.warning(self, '打不开文件夹', '目录还不存在，请先保存一张报警截图')
                return
            os.startfile(d)
        except EvidenceError as exc:
            QMessageBox.warning(self, '打不开文件夹', str(exc))
        except OSError:
            QMessageBox.warning(self, '打不开文件夹', '请检查本机截图目录和访问权限')

    def _delete_selected(self):
        paths = self._selected_paths()
        if not paths:
            return
        try:
            total = sum(os.path.getsize(checked_shot(p, self._dir(), managed_only=True))
                        for p in paths)
        except (EvidenceError, OSError):
            QMessageBox.warning(self, '无法删除', '选中项不是当前目录的受管截图，请刷新后重试')
            return
        ans = QMessageBox.question(
            self, '删除报警截图',
            '将把 %d 张截图（%s）送进 Windows 回收站。\n\n'
            '日志里的文字记录不受影响，只是以后双击那一行看不到图了。\n'
            '误删可以到回收站还原。确定继续？' % (len(paths), _human_size(total)),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        # 确认窗口打开期间，目录或选中的文件都可能已经更换。
        try:
            paths = [checked_shot(p, self._dir(), managed_only=True) for p in paths]
            ok = _to_trash(paths)
        except (EvidenceError, OSError):
            ok = False
        self.reload()
        if not ok or any(os.path.lexists(p) for p in paths):
            QMessageBox.warning(self, '未完成删除', '截图未全部送入回收站，请检查目录和文件占用后重试')
            return
        n = len(paths)
        self.deleted.emit(n)
        QMessageBox.information(self, '已删除', '已将 %d 张报警截图送入回收站。' % n)

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._delete_selected()
            return
        super(ShotsDialog, self).keyPressEvent(ev)
