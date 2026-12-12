# SPDX-License-Identifier: AGPL-3.0-only
"""火山的 Access Token、Bark 的 Key 可以放在登录钥匙串里（2026-12-06，见 docs/2026-12-06-Mac下载即用设计.md §4.3）。

Ahoy.app（打包模式）的「云端语音…」「高级设置…」把这两样存进登录钥匙串，不写进设置文件——和 AI 接口的
Key 同一套做法（``task_server/providers.py`` 的 ``KeychainKeys``）：App 用 ``/usr/bin/security`` 写、ACL 只信任
它自己（``-T /usr/bin/security``），所以这个常驻进程用 ``security find-generic-password -w`` 读它不会弹授权框。

**先看进程环境变量和 .env，那里空着才看钥匙串。** 仓库模式（开发者的 ``.env`` 里写着凭据）因此一点不变：
``.env`` 有值就用 ``.env`` 的，钥匙串里有没有都不看。

- 只在网关启动时读一次（``ws_server.main`` / ``__main__.main``）。改了要重启网关——App 存完会自己重启它。
- 值从 stdout 出来，不经 argv；**日志里只有键名**（「从钥匙串读到 VOLC_ACCESS_TOKEN」），从不记值。
- Windows 上读凭据管理器里的同名条目（``speech2agent.volc/access_token``、``speech2agent.bark/key``，
  见 :mod:`voice_gateway.wincred`；用 ``python -m task_server.keystore set volc`` 存）。
- 别的系统、或者 macOS 上没有 ``/usr/bin/security``：什么都不做。

钥匙串里的位置和 App 那边（``Protocol/ServiceSettings.swift`` 的 ``ServiceSecrets.items``）一字不差，两边单测各钉一份。
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

SECURITY_BIN = "/usr/bin/security"

# 单测总开关：``tests/conftest.py`` 把它关掉，任何测试（包括调 ``ws_server.main()`` 的）都碰不到真的钥匙串。
ENABLED = True

# (Settings 字段, .env 里的键, 钥匙串 service, account)
SECRETS: tuple[tuple[str, str, str, str], ...] = (
    ("volc_access_token", "VOLC_ACCESS_TOKEN", "speech2agent.volc", "access_token"),
    ("bark_key", "BARK_KEY", "speech2agent.bark", "key"),
)

Reader = Callable[[str, str], "str | None"]


def read_keychain(service: str, account: str, *, binary: str = SECURITY_BIN) -> str | None:
    """``security find-generic-password -s <service> -a <account> -w``。没有 / 出错 = None。"""
    try:
        done = subprocess.run(
            [binary, "find-generic-password", "-s", service, "-a", account, "-w"],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("读钥匙串失败", service=service, error=exc.__class__.__name__)
        return None
    if done.returncode != 0:
        return None
    value = done.stdout.decode("utf-8", "replace").strip()
    return value or None


def keychain_available(platform: str | None = None, binary: str = SECURITY_BIN) -> bool:
    return (platform or sys.platform) == "darwin" and Path(binary).exists()


def read_wincred(service: str, account: str) -> str | None:
    """Windows 凭据管理器里的一条。没有 / 出错 = None。"""
    from . import wincred

    try:
        return wincred.read(service, account)
    except OSError as exc:
        log.warning("读凭据管理器失败", service=service, error=exc.__class__.__name__)
        return None


def system_reader(platform: str | None = None) -> Reader | None:
    """这个系统上去哪读：macOS 钥匙串、Windows 凭据管理器，别的没有（None）。"""
    if keychain_available(platform):
        return read_keychain
    if (platform or sys.platform) == "win32":
        return read_wincred
    return None


def apply(settings, reader: Reader | None = None) -> list[str]:
    """把 ``settings`` 里空着的密钥从钥匙串补上。返回补上了哪几个（.env 里的键名），**不含值**。

    ``reader`` 给单测换成假的；不给 = 这个系统的那一个（:func:`system_reader`；没有就什么都不做）。
    """
    if reader is None:
        reader = system_reader() if ENABLED else None
        if reader is None:
            return []
    loaded: list[str] = []
    for field, env_key, service, account in SECRETS:
        current = getattr(settings, field, "") or ""
        if str(current).strip():
            continue
        value = reader(service, account)
        if value:
            setattr(settings, field, value)
            loaded.append(env_key)
    if loaded:
        log.info("从钥匙串读到", keys=",".join(loaded))
    return loaded
