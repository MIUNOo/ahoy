# SPDX-License-Identifier: AGPL-3.0-only
"""起子进程、收子进程在各系统上不一样的那几处，收在一个地方（2026-12-09，Windows 移植）。

- **自成一组**：登录命令（``claude auth login`` / ``codex login``）会再起浏览器助手、node 子进程，收的时候
  要整组一起收。POSIX 上是新会话（``start_new_session``）+ ``killpg``；Windows 上没有进程组信号，
  用新进程组起（``CREATE_NEW_PROCESS_GROUP``），收的时候按进程树结束（``taskkill /T``）。
- **为什么 Windows 一定要按树收**：npm 装的 ``codex`` / ``claude`` 是 ``.cmd`` 垫片，真正干活的是它起的
  node 进程。只结束我们手上那个 ``cmd.exe``，node 就成了没人管的孤儿。

macOS / Linux 上的行为和抽出来之前一样。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess

WINDOWS = os.name == "nt"
STOP_WAIT_SECONDS = 3.0


def own_group_kwargs() -> dict:
    """``create_subprocess_exec`` / ``Popen`` 的参数：让子进程自成一组，好整组收掉。"""
    if WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}
    return {"start_new_session": True}


def _taskkill_path() -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "taskkill.exe")


def kill_tree(pid: int, *, force: bool = True) -> None:
    """Windows：结束 ``pid`` 和它起的所有进程。进程已经没了不算错。"""
    args = [_taskkill_path(), "/PID", str(pid), "/T"]
    if force:
        args.append("/F")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            args, capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL,
        )


async def stop_group(proc: asyncio.subprocess.Process, *, wait: float = STOP_WAIT_SECONDS) -> None:
    """收掉用 :func:`own_group_kwargs` 起的进程和它的子孙。已经退了就什么都不做。

    POSIX：先 SIGTERM 整组，等 ``wait`` 秒，不退再 SIGKILL。Windows：控制台程序收不到「请退出」，
    直接按进程树结束。
    """
    if proc.returncode is not None:
        return
    if WINDOWS:
        await asyncio.to_thread(kill_tree, proc.pid)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=wait)
        return
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, sig)
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.send_signal(sig)
        try:
            await asyncio.wait_for(proc.wait(), timeout=wait)
            return
        except TimeoutError:
            continue


def terminate(proc: asyncio.subprocess.Process) -> None:
    """请它退出（没自成一组的子进程，比如 codex app-server）。Windows 上连它的子进程一起结束。"""
    if WINDOWS:
        kill_tree(proc.pid)
        return
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()


__all__ = ["WINDOWS", "kill_tree", "own_group_kwargs", "stop_group", "terminate"]
