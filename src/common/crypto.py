"""API Key 落盘加密：Windows DPAPI（与 Chrome 保存密码同机制）。

注意：DPAPI 绑定当前 Windows 用户 → 数据库拷到别的机器解不开。
这是刻意设计（防密钥随包泄露）；迁移后在新机管理窗口重填一次即可（1 分钟）。
"""
from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(raw: bytes) -> _DATA_BLOB:
    buf = ctypes.create_string_buffer(raw)
    return _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _unblob(blob: _DATA_BLOB) -> bytes:
    out = ctypes.string_at(blob.pbData, blob.cbData) if blob.cbData else b""
    ctypes.windll.kernel32.LocalFree(blob.pbData)
    return out


def protect(data: str) -> str:
    """明文 → DPAPI 加密后 base64 存库"""
    if not data:
        return ""
    raw = data.encode("utf-8")
    out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(_blob(raw)), b"xiaozhuo", None, None, None, 0, ctypes.byref(out)
    )
    if not ok:
        raise OSError("CryptProtectData failed")
    return base64.b64encode(_unblob(out)).decode("ascii")


def unprotect(token: str) -> str:
    """base64 密文 → 明文。跨机/换用户解不开时返回空串（上层引导重填）。"""
    if not token:
        return ""
    try:
        raw = base64.b64decode(token.encode("ascii"))
    except Exception:
        return ""
    out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(_blob(raw)), None, None, None, None, 0, ctypes.byref(out)
    )
    if not ok:
        return ""
    return _unblob(out).decode("utf-8", errors="replace")


def mask(secret: str) -> str:
    """展示用打码：sk-abcdef1234 → sk-a••••1234"""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "••••"
    return secret[:4] + "••••" + secret[-4:]
