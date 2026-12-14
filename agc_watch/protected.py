# -*- coding: utf-8 -*-
"""由 Windows 当前用户保护本机的通知目标、令牌和流地址。"""
import base64
import ctypes
import json
import os
from copy import deepcopy


class _Blob(ctypes.Structure):
    _fields_ = [('size', ctypes.c_uint32), ('data', ctypes.c_void_p)]


def _crypt(data, decrypt=False):
    if os.name != 'nt':
        raise ValueError('保存或读取受保护的连接设置需要 Windows 用户账户')
    buf = ctypes.create_string_buffer(data)
    src = _Blob(len(data), ctypes.addressof(buf))
    result = _Blob()
    dll = ctypes.WinDLL('crypt32', use_last_error=True)
    fn = dll.CryptUnprotectData if decrypt else dll.CryptProtectData
    # CRYPTPROTECT_UI_FORBIDDEN；不使用机器范围，其他用户不能解密。
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError('无法保护或读取连接设置，请使用原 Windows 用户检查配置')
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def has_connections(cfg):
    n = cfg.get('notify', {})
    return bool(n.get('webhook') or n.get('ntfy_token')
                or cfg.get('source', {}).get('stream', {}).get('url'))


def seal(cfg):
    if not has_connections(cfg):
        return cfg
    stored = deepcopy(cfg)
    n = stored.setdefault('notify', {})
    stream = stored.setdefault('source', {}).setdefault('stream', {})
    # 通道、地址、授权和令牌作为一个整体，避免替换其中某个字段造成串投。
    connections = {k: n.pop(k, '') for k in ('webhook', 'webhook_kind', 'ntfy_token', 'approved')}
    connections['stream_url'] = stream.pop('url', '')
    data = json.dumps(connections, ensure_ascii=False).encode('utf-8')
    stored['protected_connections'] = base64.b64encode(_crypt(data)).decode('ascii')
    return stored


def unseal(cfg):
    if not isinstance(cfg, dict):
        return
    if 'protected_connections' not in cfg:
        # 旧版明文仍可读取，但不能用手写的授权字段放行自建目标。
        if isinstance(cfg.get('notify'), dict):
            cfg['notify'].pop('approved', None)
        return
    try:
        data = base64.b64decode(cfg.pop('protected_connections'), validate=True)
        values = json.loads(_crypt(data, decrypt=True))
        stream = cfg.setdefault('source', {}).setdefault('stream', {})
        stream['url'] = values.pop('stream_url')
        n = cfg.setdefault('notify', {})
        for key in ('webhook', 'webhook_kind', 'ntfy_token', 'approved'):
            if values[key] or key != 'approved':
                n[key] = values[key]
            else:
                n.pop(key, None)
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError('连接设置无法解密，请使用原 Windows 账户并检查配置备份') from exc
