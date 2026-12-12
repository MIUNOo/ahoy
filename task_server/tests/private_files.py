# SPDX-License-Identifier: AGPL-3.0-only
"""测试用：断言一个文件 / 目录「只有当前用户能访问」，以及反过来把它放宽。

macOS / Linux 上看权限位（文件 0600、目录 0700）。Windows 上权限位不说明问题，看访问控制表：
``icacls`` 列出来的每一条都必须是当前用户、而且不是继承来的。
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

EVERYONE_SID = "*S-1-1-0"


def _icacls(*args: str) -> str:
    done = subprocess.run(["icacls", *args], capture_output=True, text=True, timeout=30, check=True)
    return done.stdout


def windows_principals(path: Path | str) -> list[tuple[str, str]]:
    """``icacls <path>`` 的输出 → [(主体, 权限串)]。"""
    text = _icacls(str(path))
    first, _, rest = text.partition("\n")
    lines = [first[len(str(path)):]] + rest.splitlines()
    out: list[tuple[str, str]] = []
    for line in lines:
        line = line.strip()
        if not line or line.lower().startswith("successfully processed"):
            continue
        principal, sep, rights = line.partition(":(")
        if sep:
            out.append((principal.strip(), "(" + rights))
    return out


def assert_private(path: Path | str, *, directory: bool = False) -> None:
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(path).st_mode) == (0o700 if directory else 0o600)
        return
    me = os.environ["USERNAME"].lower()
    aces = windows_principals(path)
    assert aces, f"{path} 没有任何访问控制项"
    for principal, rights in aces:
        assert principal.lower().rsplit("\\", 1)[-1] == me, f"{path} 还给了 {principal} 权限"
        assert "(I)" not in rights, f"{path} 的权限是继承来的：{rights}"


def loosen(path: Path | str) -> None:
    """让别人也能读（测试「重写之后又收紧了」用）。"""
    if os.name != "nt":
        os.chmod(path, 0o644)
    else:
        _icacls(str(path), "/grant", f"{EVERYONE_SID}:R")
