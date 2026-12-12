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

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QIcon, QImageReader, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout,
                               QLabel, QListWidget, QListWidgetItem,
                               QMessageBox, QPushButton, QVBoxLayout)

from . import QSS

SHOT_EXT = ('.jpg', '.jpeg', '.png', '.bmp')
THUMB = QSize(176, 99)


def _to_trash(paths):
    """把文件送进回收站；失败则返回 False，由调用方决定是否强删。

    用 Win32 的 SHFileOperation + FOF_ALLOWUNDO：和资源管理器里按 Delete 同一套语义，
    误删可以恢复。非 Windows 或调用失败时不静默强删。
    """
    if not paths:
        return True
    try:
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [('hwnd', wintypes.HWND),
                        ('wFunc', wintypes.UINT),
                        ('pFrom', wintypes.LPCWSTR),
                        ('pTo', wintypes.LPCWSTR),
                        ('fFlags', ctypes.c_uint16),
                        ('fAnyOperationsAborted', wintypes.BOOL),
                        ('hNameMappings', ctypes.c_void_p),
                        ('lpszProgressTitle', wintypes.LPCWSTR)]

        buf = '\0'.join(os.path.abspath(p) for p in paths) + '\0\0'
        op = SHFILEOPSTRUCTW()
        op.wFunc = 3                      # FO_DELETE
        op.pFrom = buf
        op.fFlags = 0x0040 | 0x0010 | 0x0004 | 0x0400   # ALLOWUNDO|NOCONFIRM|SILENT|NOERRORUI
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return rc == 0 and not op.fAnyOperationsAborted
    except Exception:
        return False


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

        self.lbl_hint = QLabel('双击缩略图看大图；选中后按 Delete 键或点「删除选中」'
                               '送进回收站。截图只在报警时生成，恢复与重复提醒不占图。')
        self.lbl_hint.setObjectName('hint')
        self.lbl_hint.setWordWrap(True)
        lay.addWidget(self.lbl_hint)

        self.reload()

    # ------------------------------------------------------------------
    def _dir(self):
        d = getattr(self.store, 'snap_dir', '') or ''
        return d

    def _files(self):
        d = self._dir()
        if not d or not os.path.isdir(d):
            return []
        out = []
        for name in os.listdir(d):
            if not name.lower().endswith(SHOT_EXT):
                continue
            p = os.path.join(d, name)
            try:
                out.append((os.path.getmtime(p), p))
            except OSError:
                pass
        out.sort(reverse=True)
        return out

    @staticmethod
    def _stamp(path):
        name = os.path.basename(path)
        try:
            return time.strftime('%H:%M:%S', time.strptime(name[:15], '%Y%m%d_%H%M%S'))
        except Exception:
            return ''

    def _task_of(self, path):
        name = os.path.basename(path)
        body = os.path.splitext(name)[0]
        prefix = ''
        if body.startswith('TB_'):          # 功能测试台存的图，和正式报警分开标
            prefix = '测试台 · '
            body = body[3:]
        tag = body[16:] if len(body) > 16 else ''
        return prefix + self._names.get(tag, tag or '事件')

    def reload(self):
        sel = self._selected_paths()
        self.list.clear()
        files = self._files()
        total = 0
        for mtime, path in files:
            try:
                total += os.path.getsize(path)
            except OSError:
                pass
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
                                  % (n, _human_size(total), self._dir()))
        else:
            self.lbl_info.setText('还没有报警截图　·　%s' % (self._dir() or '未设置目录'))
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
        for p in paths[:1]:
            try:
                os.startfile(p)
            except Exception as exc:
                QMessageBox.warning(self, '打不开截图', str(exc))

    def _open_dir(self):
        d = self._dir()
        try:
            if d and not os.path.isdir(d):
                os.makedirs(d)
            os.startfile(d)
        except Exception as exc:
            QMessageBox.warning(self, '打不开文件夹', str(exc))

    def _delete_selected(self):
        paths = [p for p in self._selected_paths()
                 if os.path.exists(p)]
        if not paths:
            return
        total = 0
        for p in paths:
            try:
                total += os.path.getsize(p)
            except OSError:
                pass
        ans = QMessageBox.question(
            self, '删除报警截图',
            '将把 %d 张截图（%s）送进 Windows 回收站。\n\n'
            '日志里的文字记录不受影响，只是以后双击那一行看不到图了。\n'
            '误删可以到回收站还原。确定继续？' % (len(paths), _human_size(total)),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        ok = _to_trash(paths)
        if not ok:
            ans = QMessageBox.question(
                self, '无法送入回收站',
                '系统回收站接口不可用（或部分文件被占用）。\n'
                '是否直接永久删除这 %d 张截图？' % len(paths),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
            for p in paths:
                try:
                    os.remove(p)
                except OSError:
                    pass
        n = len(paths)
        self.reload()
        self.deleted.emit(n)
        QMessageBox.information(self, '已删除', '已删除 %d 张报警截图。' % n)

    def keyPressEvent(self, ev):
        if ev.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self._delete_selected()
            return
        super(ShotsDialog, self).keyPressEvent(ev)
