# SPDX-License-Identifier: AGPL-3.0-only
"""「请退出」的信号让网关走正常收尾（2026-12-09，``__main__.install_stop_signals``）。

真起一个子进程、真发信号：

- macOS / Linux：SIGTERM 和 SIGINT（事件循环上的处理器，和以前一样）；
- Windows：Ctrl+Break（``CTRL_BREAK_EVENT``）。事件循环不支持 ``add_signal_handler``，走的是
  ``signal.signal`` 那条退路。子进程要和发信号的进程在同一个控制台上，所以中间隔一个自带新控制台的
  小「监工」进程（pytest 自己有没有控制台不一定）。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"

SERVICE = """
import asyncio, sys
from voice_gateway.__main__ import install_stop_signals

async def main():
    stop = asyncio.Event()
    install_stop_signals(asyncio.get_running_loop(), stop)
    print("ready", flush=True)
    await asyncio.wait_for(stop.wait(), timeout=60)
    print("stopped cleanly", flush=True)

asyncio.run(main())
"""

# Windows 的监工：自己在一个新控制台里，起服务（新进程组），等它就绪，发 Ctrl+Break，把结果写进文件。
SUPERVISOR = """
import signal, subprocess, sys
service, result = sys.argv[1], sys.argv[2]
proc = subprocess.Popen([sys.executable, "-c", service], stdout=subprocess.PIPE, text=True,
                        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
first = proc.stdout.readline().strip()
proc.send_signal(signal.CTRL_BREAK_EVENT)
try:
    rest = proc.communicate(timeout=30)[0].strip()
    code = proc.returncode
except subprocess.TimeoutExpired:
    proc.kill()
    rest, code = "TIMEOUT", -1
with open(result, "w", encoding="utf-8") as f:
    f.write(f"{first}|{rest}|{code}")
"""


def _env() -> dict[str, str]:
    return {**os.environ, "PYTHONPATH": str(SRC)}


@pytest.mark.skipif(os.name == "nt", reason="POSIX 信号（SIGTERM / SIGINT）；Windows 的 Ctrl+Break 在下一条测")
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGINT"])
def test_posix_signal_stops_cleanly(sig):
    proc = subprocess.Popen([sys.executable, "-c", SERVICE], stdout=subprocess.PIPE, text=True, env=_env())
    try:
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(getattr(signal, sig))
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert out.strip() == "stopped cleanly" and proc.returncode == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows 的 Ctrl+Break（CTRL_BREAK_EVENT）；POSIX 信号在上一条测")
def test_windows_ctrl_break_stops_cleanly(tmp_path):
    result = tmp_path / "result.txt"
    done = subprocess.run(
        [sys.executable, "-c", SUPERVISOR, SERVICE, str(result)],
        env=_env(), timeout=90, check=False, capture_output=True,
        creationflags=subprocess.CREATE_NEW_CONSOLE,  # type: ignore[attr-defined]
    )
    assert done.returncode == 0, done.stderr
    assert result.read_text(encoding="utf-8") == "ready|stopped cleanly|0"
