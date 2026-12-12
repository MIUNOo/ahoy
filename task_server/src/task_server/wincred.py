# SPDX-License-Identifier: AGPL-3.0-only
"""Windows 凭据管理器（Credential Manager）里的密钥（2026-12-09，Windows 移植第一期）。

macOS 上 AI 接口的 Key、火山的 Access Token、Bark 的 Key 放在登录钥匙串里（``/usr/bin/security``）。
Windows 上对应的地方是凭据管理器：「控制面板 › 凭据管理器 › Windows 凭据 › 普通凭据」里看得到、删得掉，
内容由系统用当前用户的登录凭据加密（DPAPI），别的用户读不到。

**为什么直接用 ctypes 调 ``advapi32``，不引入 keyring / pywin32**：要的只有 ``CredReadW`` / ``CredWriteW`` /
``CredDeleteW`` 三个函数，几十行就够；keyring 会带进来一串后端和插件发现机制，pywin32 是几十兆的二进制包。
也没有自己拿 DPAPI 加密了存文件：那样用户看不到也管不了存了什么，还得自己管文件权限。

条目名是 ``<service>/<account>``（比如 ``speech2agent.provider/deepseek``），service / account 和 macOS
钥匙串里的一字不差。类型是普通凭据（``CRED_TYPE_GENERIC``），只存在本机、不跟着域账号漫游
（``CRED_PERSIST_LOCAL_MACHINE``）。密钥按 UTF-16-LE 存，和系统自己的界面一致。

日志里只有条目名和成败，从不记值。

（``voice_gateway/wincred.py`` 和 ``task_server/wincred.py`` 是同一份，两个包互不依赖，各带一份。）
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168
# CRED_MAX_CREDENTIAL_BLOB_SIZE = 5 * 512 字节。
MAX_BLOB_BYTES = 2560


class WinCredError(OSError):
    """凭据管理器的调用失败了（不是「没有这一条」）。"""


class _CREDENTIALW(ctypes.Structure):
    _fields_ = [
        ("Flags", wintypes.DWORD),
        ("Type", wintypes.DWORD),
        ("TargetName", wintypes.LPWSTR),
        ("Comment", wintypes.LPWSTR),
        ("LastWritten", wintypes.FILETIME),
        ("CredentialBlobSize", wintypes.DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", wintypes.DWORD),
        ("AttributeCount", wintypes.DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", wintypes.LPWSTR),
        ("UserName", wintypes.LPWSTR),
    ]


def available() -> bool:
    return os.name == "nt"


def target_name(service: str, account: str) -> str:
    return f"{service}/{account}"


_api = None


def _advapi32():
    global _api
    if _api is None:
        api = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
        api.CredReadW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
        ]
        api.CredReadW.restype = wintypes.BOOL
        api.CredWriteW.argtypes = [ctypes.POINTER(_CREDENTIALW), wintypes.DWORD]
        api.CredWriteW.restype = wintypes.BOOL
        api.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
        api.CredDeleteW.restype = wintypes.BOOL
        api.CredFree.argtypes = [ctypes.c_void_p]
        api.CredFree.restype = None
        _api = api
    return _api


def _fail(what: str) -> WinCredError:
    code = ctypes.get_last_error()  # type: ignore[attr-defined]
    return WinCredError(code, f"{what} failed (Windows error {code})")


def read(service: str, account: str) -> str | None:
    """读一条。没有这一条 = None；别的失败抛 :class:`WinCredError`。"""
    api = _advapi32()
    found = ctypes.POINTER(_CREDENTIALW)()
    if not api.CredReadW(target_name(service, account), CRED_TYPE_GENERIC, 0, ctypes.byref(found)):
        if ctypes.get_last_error() == ERROR_NOT_FOUND:  # type: ignore[attr-defined]
            return None
        raise _fail("CredReadW")
    try:
        cred = found.contents
        blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize) if cred.CredentialBlobSize else b""
    finally:
        api.CredFree(found)
    if not blob:
        return None
    try:
        text = blob.decode("utf-16-le")
    except UnicodeDecodeError:
        text = blob.decode("utf-8", "replace")
    text = text.strip().strip("\x00")
    return text or None


def exists(service: str, account: str) -> bool:
    return read(service, account) is not None


def write(service: str, account: str, secret: str) -> None:
    """存一条（已有就覆盖）。"""
    blob = secret.encode("utf-16-le")
    if not blob:
        raise ValueError("empty secret")
    if len(blob) > MAX_BLOB_BYTES:
        raise ValueError("secret too long for the Windows Credential Manager")
    buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = _CREDENTIALW()
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target_name(service, account)
    cred.Comment = "Ahoy"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.UserName = account
    if not _advapi32().CredWriteW(ctypes.byref(cred), 0):
        raise _fail("CredWriteW")


def delete(service: str, account: str) -> bool:
    """删一条。本来就没有返回 False。"""
    if _advapi32().CredDeleteW(target_name(service, account), CRED_TYPE_GENERIC, 0):
        return True
    if ctypes.get_last_error() == ERROR_NOT_FOUND:  # type: ignore[attr-defined]
        return False
    raise _fail("CredDeleteW")


__all__ = ["WinCredError", "available", "delete", "exists", "read", "target_name", "write"]
