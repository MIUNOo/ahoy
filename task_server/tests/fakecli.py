# SPDX-License-Identifier: AGPL-3.0-only
"""测试用的假命令行：内容是一段 Python，在 macOS / Linux / Windows 上都真的起得来。

- POSIX：一个带 shebang、有可执行位的脚本，路径就是给的那个；
- Windows：``<名字>.exe``——一个**真的原生程序**（:func:`native_stub`），它再起 Python 跑那段代码。
  所以「起一个程序、它再起真正干活的进程、收的时候要按进程树收」这条路测得到。

2026-12-12 以前 Windows 上造的是 ``.cmd`` 垫片，结果「``.cmd`` 根本不该被执行」这一类问题在 CI 上
一直看不出来（真机上 ``claude-agent-sdk`` 直接拒绝 npm 的 ``claude.cmd``）。现在批处理一律不执行，
假命令行也就不能再是批处理。要测 npm 那种布局，用 :func:`npm_layout`：垫片 + 它背后的原生程序。

返回真正可执行的那个路径。
"""

from __future__ import annotations

import io
import os
import platform
import stat
import sys
import time
import zipfile
from pathlib import Path


def native_stub(path: Path, source: str) -> Path:
    """在 ``path``（``.exe``）造一个原生程序，运行时用这个 Python 跑 ``source``。只在 Windows 上起得来。

    用的是 pip 自己给控制台脚本造 ``.exe`` 的办法：distlib 的启动器 + ``#!python`` 一行 + 一个带
    ``__main__.py`` 的 zip。不需要编译器。
    """
    from pip._vendor import distlib

    arm = platform.machine().lower() in ("arm64", "aarch64")
    launcher = Path(distlib.__file__).parent / ("t64-arm.exe" if arm else "t64.exe")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__main__.py", source)
    python = sys.executable
    shebang = f'#!"{python}"\r\n' if " " in python else f"#!{python}\r\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(launcher.read_bytes() + shebang.encode("utf-8") + archive.getvalue())
    return path


def fake_cli(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        return native_stub(path.parent / (path.name + ".exe"), source)
    path.write_text(f"#!{sys.executable}\n{source}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# npm 的 cmd-shim 给「目标是 .exe」的包写的垫片（Claude Code 2.1.x 的 ``claude.cmd`` 就是这个样子）。
CMD_SHIM_EXE = (
    "@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n"
    'CALL :find_dp0\r\n"%dp0%\\{target}"   %*\r\n'
)
# 给「目标是 node 脚本」的包写的（``codex.cmd``）。
CMD_SHIM_NODE = (
    "@ECHO off\r\nGOTO start\r\n:find_dp0\r\nSET dp0=%~dp0\r\nEXIT /b\r\n:start\r\nSETLOCAL\r\n"
    'CALL :find_dp0\r\n\r\nIF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n) ELSE (\r\n'
    '  SET "_prog=node"\r\n  SET PATHEXT=%PATHEXT:;.JS;=;%\r\n)\r\n\r\n'
    'endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\\{target}" %*\r\n'
)


def npm_layout(prefix: Path, name: str, source: str | None = None, *, native: bool = True) -> tuple[Path, Path]:
    """在 ``prefix``（npm 全局目录）下摆出 npm 在 Windows 上装 claude / codex 的样子，返回 (垫片, 原生程序)。

    ``source`` 给了就造一个真起得来的原生程序（只在 Windows 上）；不给就写一个只有 ``MZ`` 文件头的假 PE
    （哪个系统上都行，只用来测「找得到」）。``native=False``：不放原生程序（没跑安装脚本 / 缺可选依赖）。
    """
    prefix.mkdir(parents=True, exist_ok=True)
    if name == "claude":
        package = prefix / "node_modules" / "@anthropic-ai" / "claude-code"
        real = package / "bin" / "claude.exe"
        shim_text = CMD_SHIM_EXE.format(target="node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe")
        (package / "bin").mkdir(parents=True, exist_ok=True)
        if not native:
            # 没跑 postinstall 时的占位文件：不是 PE。
            real.write_text("echo claude native binary not installed\n", encoding="utf-8")
    elif name == "codex":
        package = prefix / "node_modules" / "@openai" / "codex"
        (package / "bin").mkdir(parents=True, exist_ok=True)
        (package / "bin" / "codex.js").write_text("// launcher\n", encoding="utf-8")
        real = (
            package / "node_modules" / "@openai" / "codex-win32-x64" / "vendor"
            / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
        )
        shim_text = CMD_SHIM_NODE.format(target="node_modules\\@openai\\codex\\bin\\codex.js")
    else:
        raise ValueError(name)
    (package / "package.json").write_text("{}", encoding="utf-8")
    if native:
        if source is None:
            real.parent.mkdir(parents=True, exist_ok=True)
            real.write_bytes(b"MZ\x90\x00fake")
        else:
            native_stub(real, source)
    shim = prefix / f"{name}.cmd"
    shim.write_text(shim_text, encoding="utf-8", newline="")
    # npm 还会放一个给 Git Bash 的无后缀脚本和一个 .ps1：都不该被认成命令。
    (prefix / name).write_text("#!/bin/sh\n", encoding="utf-8")
    (prefix / f"{name}.ps1").write_text("#!/usr/bin/env pwsh\n", encoding="utf-8")
    return shim, real


def wheel_claude() -> Path | None:
    """测试环境里 ``claude-agent-sdk`` 的包带的那份真的 Claude Code（Windows x64 的包里有），没有 = None。

    只给测试当「用户自己装的 Claude Code」的替身：要一个真的命令行时用它，路径照用户装的那样明着交给
    被测的代码。Ahoy 自己从不找它，安装包里也没有它（构建时删掉，``windows/scan-bundle.py`` 把关）。
    """
    import importlib.util

    spec = importlib.util.find_spec("claude_agent_sdk")
    if spec is None or not spec.origin:
        return None
    exe = Path(spec.origin).parent / "_bundled" / ("claude.exe" if os.name == "nt" else "claude")
    return exe if exe.is_file() else None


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
