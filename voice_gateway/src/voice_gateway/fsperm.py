# SPDX-License-Identifier: AGPL-3.0-only
"""「只有我自己能读写」的文件和目录，跨平台的一个入口（2026-12-09，Windows 移植）。

macOS / Linux 上就是 ``chmod 0600``（目录 ``0700``），和以前逐处写的一样。Windows 上 ``chmod`` 只管
只读位，挡不住同一台机器上的别的用户——仓库放在 ``C:\\code`` 这类地方时，新建的文件默认继承
「Authenticated Users 可读写」。所以那里改访问控制表：去掉继承、只留当前用户（``icacls``，系统自带）。

本机口令（``console_token``）、推送密钥、允许的文件夹名单都靠这个：手机那一侧永远读不到、改不了它们，
这条规矩在 Windows 上也得成立。

（``voice_gateway/fsperm.py`` 和 ``task_server/fsperm.py`` 是同一份，两个包互不依赖，各带一份。）
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

ICACLS_TIMEOUT = 10


def _windows_user() -> str | None:
    name = (os.environ.get("USERNAME") or "").strip()
    if not name:
        return None
    domain = (os.environ.get("USERDOMAIN") or "").strip()
    return f"{domain}\\{name}" if domain else name


def _icacls_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "icacls.exe")


def _restrict_windows(path: str, directory: bool) -> bool:
    user = _windows_user()
    if user is None:
        return False
    grant = f"{user}:(OI)(CI)F" if directory else f"{user}:F"
    # 两步：先 /reset 把显式写上去的条目清掉（别人后来加的、Python 的 mkdir(0o700) 给 SYSTEM 和
    # Administrators 写的），这时只剩继承来的；再去掉继承、只留当前用户。只做第二步的话，
    # 别的显式条目会原样留着。
    for args in (["/reset"], ["/inheritance:r", "/grant:r", grant]):
        try:
            done = subprocess.run(
                [_icacls_path(), path, *args],
                capture_output=True, timeout=ICACLS_TIMEOUT, check=False, stdin=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        if done.returncode != 0:
            return False
    return True


def restrict_to_user(path: str | Path, *, directory: bool = False) -> bool:
    """把 ``path`` 收紧成只有当前用户能访问。成了返回 True；不成记一条警告（不带内容），返回 False。"""
    text = str(path)
    if os.name == "nt":
        ok = _restrict_windows(text, directory)
    else:
        try:
            os.chmod(text, 0o700 if directory else 0o600)
            ok = True
        except OSError:
            ok = False
    if not ok:
        log.warning("收紧文件权限失败", name=os.path.basename(text))
    return ok


__all__ = ["restrict_to_user"]
