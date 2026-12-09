# SPDX-License-Identifier: AGPL-3.0-only
"""测试用的假命令行：内容是一段 Python，在 macOS / Linux / Windows 上都真的起得来。

- POSIX：一个带 shebang、有可执行位的脚本，路径就是给的那个；
- Windows：``<名字>.cmd`` 垫片（``@python <名字>.py %*``）——和 npm 装出来的 ``codex.cmd`` 一个形状，
  所以「起 .cmd、它再起真正干活的进程、收的时候要按进程树收」这条路测得到。

返回真正可执行的那个路径。
"""

from __future__ import annotations

import os
import stat
import sys
import time
from pathlib import Path


def fake_cli(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        script = path.parent / (path.name + ".py")
        script.write_text(source, encoding="utf-8")
        shim = path.parent / (path.name + ".cmd")
        shim.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8", newline="")
        return shim
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def alive(pid: int) -> bool:
    """这个进程还在不在。**不要**在 Windows 上用 ``os.kill(pid, 0)``：那里它会把进程结束掉。"""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 258  # WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return not alive(pid)
