#!/usr/bin/env python3
"""守着一个 WSL 会话，让虚拟机不被回收。

用 pythonw.exe 跑（无控制台），所以不会像计划任务拉起 powershell 那样
每次都闪一个黑框 —— 用户抱怨的正是这个。

**不轮询。** 之前是每 5 分钟起一次 PowerShell 检查锚点在不在，既闪窗又浪费。
这里改成常驻：拉起一个 ``wsl ... sleep infinity`` 然后阻塞等它结束，它一死
立刻重来。等价的自愈能力，但平时完全静默、零开销。

只在 WSL 的 vmIdleTimeout 不生效时才需要它。生效的话这个脚本可以整个不装。
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time

# 不给子进程分配控制台，否则即使父进程无窗口，wsl.exe 自己也会闪一下
CREATE_NO_WINDOW = 0x08000000

# 锚点意外退出后等多久重来。给 WSL 一点时间收拾干净，也避免
# 在 wsl.exe 持续失败时把 CPU 打满。
RESTART_DELAY_SECONDS = 5


def run(distro: str) -> None:
    while True:
        try:
            proc = subprocess.Popen(
                ["wsl.exe", "-d", distro, "-u", "root", "--exec", "/bin/sleep", "infinity"],
                creationflags=CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            time.sleep(RESTART_DELAY_SECONDS)
            continue

        # 阻塞到锚点结束。正常情况下永远不会返回 —— 会返回就说明
        # WSL 被关掉了（wsl --shutdown、系统休眠恢复、崩溃等）。
        proc.wait()
        time.sleep(RESTART_DELAY_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--distro", default="Ubuntu-24.04")
    args = parser.parse_args()
    try:
        run(args.distro)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
