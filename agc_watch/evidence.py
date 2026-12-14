# -*- coding: utf-8 -*-
"""本机存证边界。目录校验只读；仅新建文件时生成归属标记。"""

import ctypes
import os
import re
import stat
import time
from pathlib import Path
from uuid import uuid4


class EvidenceError(ValueError):
    """可直接向值班人员显示的存证错误，不带现场路径。"""


_LOCAL = '请选择本机固定磁盘上的独立目录，不使用网络、同步或链接目录'
_LINK = '存证位置含链接或非普通文件，请改用本机独立目录'
_MARKER = '.agc-watch-{}.id'
_SHOT = re.compile(r'(?:TB_)?\d{8}_\d{6}_[^/\\:]+\.jpe?g', re.I)
_MANAGED = re.compile(r'(?:TB_)?\d{8}_\d{6}_(?P<version>agc2?)_(?P<token>[0-9a-f]{32})_'
                      r'[0-9a-f]{32}_[A-Za-z0-9_-]{1,48}\.jpg')
_LOG = re.compile(r'(?:AGC-\d{4}-\d{2}-\d{2}|crash_\d{8}_\d{6}(?:_[a-f0-9]{32})?)\.log', re.ASCII)


def _inspect(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise EvidenceError('无法检查存证位置，请核对目录和访问权限') from exc
    if os.name == 'nt' and info.st_file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT
                                                      | stat.FILE_ATTRIBUTE_OFFLINE):
        raise EvidenceError(_LINK)
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise EvidenceError(_LINK)
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise EvidenceError(_LINK)
    return True


def checked_dir(path, root=None):
    """先做纯路径检查，再按父到子顺序检查；不能先 resolve 或探测网络路径。"""
    if not isinstance(path, (str, os.PathLike)) or not path:
        raise EvidenceError(_LOCAL)
    p = Path(path)
    if '..' in p.parts or (p.anchor and not p.is_absolute()):
        raise EvidenceError(_LOCAL)
    # 已定位的绝对目录不能因调用进程改变工作目录而失效。
    base = Path(root or (Path(__file__).parent.parent if p.is_absolute() else os.getcwd())).absolute()
    p = base / p
    if p == p.parent or p == base or p in base.parents or p.anchor.startswith(('\\\\', '//')):
        raise EvidenceError(_LOCAL)
    if os.name == 'nt':
        if any(os.path.isreserved(s) or re.search(r'~[0-9]+(?:\.|$)', s) for s in p.parts[1:]):
            raise EvidenceError(_LOCAL)
        if ctypes.windll.kernel32.GetDriveTypeW(p.anchor) != 3:  # DRIVE_FIXED
            raise EvidenceError(_LOCAL)
        for name in ('OneDrive', 'OneDriveConsumer', 'OneDriveCommercial'):
            sync = os.environ.get(name)
            if sync and p.is_relative_to(sync):
                raise EvidenceError(_LOCAL)
        if any(s.lower() in ('onedrive', 'dropbox', 'google drive', 'iclouddrive')
               or s.lower().startswith('onedrive - ') for s in p.parts):
            raise EvidenceError(_LOCAL)
    for part in (*reversed(p.parents), p):
        if not _inspect(part, directory=True):
            break
    return str(p)


def _dedicated(folder, kind):
    """旧版专用目录可继续使用，不把混放的用户目录标成本程序所有。"""
    marker = _MARKER.format(kind)
    pattern = _SHOT if kind == 'shots' else _LOG
    if not folder.exists():
        return
    for entry in folder.iterdir():
        if entry.name != marker and not pattern.fullmatch(entry.name):
            raise EvidenceError('截图与日志请分别选择专用目录，不与其他文件混放')
        _inspect(entry)


def require_separate(shots, logs):
    if shots.is_relative_to(logs) or logs.is_relative_to(shots):
        raise EvidenceError('截图目录与日志目录必须分开，不能相同或相互包含')


def validate_dirs(root, snap_dir, log_dir):
    shots, logs = (Path(checked_dir(d, root)) for d in (snap_dir, log_dir))
    require_separate(shots, logs)
    for folder, kind in ((shots, 'shots'), (logs, 'logs')):
        if not owner(folder, kind):
            _dedicated(folder, kind)
    return shots, logs


def owner(folder, kind, *, create=False):
    """不追认旧文件。只有新建时绑定到本目录随机标记的文件才参与清理。"""
    marker = folder / _MARKER.format(kind)
    if not _inspect(marker):
        if not create:
            return None
        _dedicated(folder, kind)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            with marker.open('x', encoding='ascii') as f:
                token = uuid4().hex
                f.write(token)
                return token
        except FileExistsError:
            _inspect(marker)
    with marker.open('rb') as f:
        data = f.read(33)
    if not re.fullmatch(rb'[0-9a-f]{32}', data):
        raise EvidenceError('存证目录标记异常，请保留原件并选择新的空目录')
    return data.decode('ascii')


def checked_log(folder, day, root):
    if not _LOG.fullmatch('AGC-%s.log' % day):
        raise EvidenceError('日志日期不正确，请检查日志目录')
    path = Path(checked_dir(folder, root)) / ('AGC-%s.log' % day)
    _inspect(path)
    return path


def _bench_dir(folder):
    return Path(checked_dir('testbench', folder))


def checked_shot(path, snap_dir, *, managed_only=False):
    """仅允许打开当前目录的普通截图；历史日志中的路径不作为访问授权。"""
    folder = Path(checked_dir(snap_dir))
    p = Path(path)
    expected = folder
    match = _MANAGED.fullmatch(p.name)
    if managed_only or match:
        if not match or match['token'] != owner(folder, 'shots'):
            raise EvidenceError('该文件不是本目录的新受管截图，已保留原件')
        if p.name.startswith('TB_'):
            expected = _bench_dir(folder)
    if (p.parent != expected or not _SHOT.fullmatch(p.name)
            or (os.name == 'nt' and os.path.isreserved(p.name)) or not _inspect(p)):
        raise EvidenceError('截图不在当前存证目录或已不可用，请核对截图设置')
    return str(p)


def managed_shots(snap_dir, root=None, *, for_cleanup=False):
    folder = Path(checked_dir(snap_dir, root))
    token = owner(folder, 'shots')
    if not token:
        return
    # 只多看一个固定的测试子目录，不递归遍历其他文件夹。
    for directory in (folder, _bench_dir(folder)):
        if not directory.is_dir():
            continue
        for path in directory.iterdir():
            match = _MANAGED.fullmatch(path.name)
            # 上版带目录标记的旧图仍可查看，但不交给自动维护。
            if not match or match['token'] != token or (for_cleanup and match['version'] != 'agc2'):
                continue
            if path.name.startswith('TB_') == (directory != folder) and _inspect(path):
                yield str(path)


def save_snapshot(frame, out_dir, tag, *, bench=False, quality=95, root=None, log_dir='logs'):
    """三个入口都只传已裁剪的任务区域；同秒同任务也绝不覆盖旧图。"""
    import cv2
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,48}', tag or ''):
        raise EvidenceError('任务编号无效，请核对任务配置')
    folder, _ = validate_dirs(root, out_dir, log_dir)
    ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise OSError('截图编码失败')
    token = owner(folder, 'shots', create=True)
    if bench:
        folder = _bench_dir(folder)
        _dedicated(folder, 'shots')
        folder.mkdir(exist_ok=True)
    stamp = time.strftime('%Y%m%d_%H%M%S')
    name = '%s%s_agc2_%s_%s_%s.jpg' % ('TB_' if bench else '', stamp, token, uuid4().hex, tag)
    path = folder / name
    with path.open('xb') as f:
        f.write(buf)
    return str(path)
