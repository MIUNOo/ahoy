# SPDX-License-Identifier: AGPL-3.0-only
"""服务自己把日志写进文件（2026-12-06，见 docs/2026-12-06-Mac下载即用设计.md §2.6）。

脚本装的 LaunchAgent（``install-launchagents.sh``）在 plist 里写死了 ``StandardOutPath``，launchd
替我们把 stdout / stderr 接到 ``~/Library/Logs/speech2agent/<label>.log``——那条路**不变**，
这个模块在那里什么都不做。

Ahoy.app 包里的 plist 是静态的，写不了 ``~``，于是由进程自己开文件：

- ``AHOY_LOG_FILE``：日志文件路径，可以以 ``~`` 开头（这里展开）。没设 / 空 = 照旧写 stdout。
  **只认进程环境变量，不读 .env**：网关和任务服务共用一份 .env，写在那里两个服务会抢同一个文件。
- ``AHOY_LOG_MAX_MB``：单个文件多大就轮转，默认 10；留 3 份旧的（``.1`` 最新）。

做法和 launchd 一样：把文件 ``dup2`` 到 fd 1 和 2，所以 ``print``、traceback、子进程继承的输出
全进同一个文件，logging 那边一行不用改。启动时超了先轮转一次，之后一条守护线程每 10 分钟看一眼。
文件 0600、目录 0700（里面的日志虽然默认不带对话内容，也还是别人不该看的东西）。
"""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from .fsperm import restrict_to_user

ENV_LOG_FILE = "AHOY_LOG_FILE"
ENV_LOG_MAX_MB = "AHOY_LOG_MAX_MB"
DEFAULT_MAX_MB = 10
KEEP = 3
CHECK_SECONDS = 600.0


def log_file_from_env(environ: dict[str, str] | None = None) -> Path | None:
    raw = (environ if environ is not None else os.environ).get(ENV_LOG_FILE, "").strip()
    if not raw:
        return None
    return Path(os.path.expanduser(raw))


def max_bytes_from_env(environ: dict[str, str] | None = None) -> int:
    raw = (environ if environ is not None else os.environ).get(ENV_LOG_MAX_MB, "").strip()
    try:
        mb = int(raw)
    except ValueError:
        mb = DEFAULT_MAX_MB
    if mb <= 0:
        mb = DEFAULT_MAX_MB
    return mb * 1024 * 1024


def rotate(path: Path, keep: int = KEEP) -> None:
    """``log`` → ``log.1`` → … → ``log.<keep>``，最老的那份扔掉。"""
    oldest = path.with_name(f"{path.name}.{keep}")
    if oldest.exists():
        oldest.unlink()
    for i in range(keep - 1, 0, -1):
        src = path.with_name(f"{path.name}.{i}")
        if src.exists():
            src.rename(path.with_name(f"{path.name}.{i + 1}"))
    if path.exists():
        path.rename(path.with_name(f"{path.name}.1"))


def rotate_if_needed(path: Path, max_bytes: int, keep: int = KEEP) -> bool:
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if size <= max_bytes:
        return False
    rotate(path, keep)
    return True


def _open_onto_std_streams(path: Path) -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except (OSError, ValueError):
                pass
    # O_BINARY 只有 Windows 有：不加的话这个 fd 是文本模式，Python 写出的 \r\n 会再被转成 \r\r\n。
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
    try:
        if os.name == "nt":
            # Windows 上 0600 不管别的用户：按路径把这个文件收紧成只有自己能读（见 fsperm）。
            restrict_to_user(path)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    finally:
        os.close(fd)
    if os.name == "nt":
        _rebind_std_streams()


def _rebind_std_streams() -> None:
    """Windows：让 ``sys.stdout`` / ``sys.stderr`` 真的写到 fd 1 / 2 上，并且用 UTF-8。

    进程挂在控制台上时，Python 的标准输出是直接拿着控制台句柄写的，不经过 fd 1——``dup2`` 之后
    ``print`` 照旧打在（看不见的）控制台上，文件里什么都没有。这里换成套在 fd 上的新流。
    """
    sys.stdout = open(1, "w", encoding="utf-8", errors="backslashreplace", buffering=1, closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", errors="backslashreplace", buffering=1, closefd=False)


def prepare_stdio() -> None:
    """Windows：标准输出被重定向到文件 / 管道时改用 UTF-8（进程一启动就调）。

    那时 Python 默认用系统代码页（英文系统是 cp1252），而日志是中文的：不改的话每写一行都抛
    ``UnicodeEncodeError``。输出是控制台时不动（Python 本来就按 Unicode 写控制台）。别的系统什么都不做。
    """
    if os.name != "nt":
        return
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


class LogFile:
    """把 fd 1 / 2 接到一个会轮转的文件上。"""

    def __init__(self, path: Path, max_bytes: int, keep: int = KEEP) -> None:
        self.path = path
        self.max_bytes = max_bytes
        self.keep = keep
        self._lock = threading.Lock()

    def open(self) -> None:
        created = not self.path.parent.exists()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if created and os.name == "nt":
            # mkdir 的 mode 在 Windows 上不起作用：我们刚建的目录按访问控制表收紧（已有的目录不动）。
            restrict_to_user(self.path.parent, directory=True)
        with self._lock:
            rotate_if_needed(self.path, self.max_bytes, self.keep)
            _open_onto_std_streams(self.path)

    def check(self) -> bool:
        """超了就轮转并重新接上。返回轮转没有。"""
        with self._lock:
            if not rotate_if_needed(self.path, self.max_bytes, self.keep):
                return False
            _open_onto_std_streams(self.path)
            return True

    def start_watcher(self, interval: float = CHECK_SECONDS) -> threading.Thread:
        def loop() -> None:
            stop = threading.Event()
            while not stop.wait(interval):
                try:
                    self.check()
                except OSError:
                    # 轮转失败（磁盘满、权限被改）不能把服务带走：接着往老文件写。
                    pass

        thread = threading.Thread(target=loop, name="log-rotate", daemon=True)
        thread.start()
        return thread


def redirect_from_env(environ: dict[str, str] | None = None) -> LogFile | None:
    """``AHOY_LOG_FILE`` 设了就把 stdout / stderr 接过去并开轮转线程；没设什么都不做。"""
    path = log_file_from_env(environ)
    if path is None:
        return None
    log_file = LogFile(path, max_bytes_from_env(environ))
    log_file.open()
    log_file.start_watcher()
    return log_file
