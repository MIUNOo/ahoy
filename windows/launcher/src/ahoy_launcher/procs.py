# SPDX-License-Identifier: AGPL-3.0-only
"""Running the services as children of the launcher, and making sure they never outlive it.

- **One launcher at a time**: a lock file held open and locked for as long as the launcher lives
  (:class:`SingleInstance`). The operating system drops the lock when the process dies, however it
  dies, so a crash never leaves a stale lock.
- **No orphans** (Windows): every service is put into a job object that is set to kill its
  processes when the last handle to it closes (:class:`KillOnCloseJob`). The launcher holds the only
  handle. Closing the window, ending the launcher in Task Manager or a crash all close that handle,
  and Windows then ends the services *and everything they started* (the agent's own processes).
- **Clean stop first**: before that backstop, the services are asked to stop the way Ctrl+Break
  would, so they close their connections and files; whatever is still alive after a grace period is
  ended by process tree.
- **Stop from elsewhere**: "Stop Ahoy" in the Start Menu cannot signal another console. It drops a
  request file that the running launcher polls (:func:`request_stop`).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .paths import Paths

WINDOWS = os.name == "nt"
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
STOP_GRACE_SECONDS = 12.0
STOP_REQUEST_TIMEOUT = 40.0


# ── one launcher at a time ────────────────────────────


class SingleInstance:
    """An exclusive lock on a file. ``acquire`` returns False when another process holds it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = None

    def acquire(self) -> bool:
        if self._handle is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")
        try:
            if WINDOWS:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        handle, self._handle = self._handle, None
        if handle is None:
            return
        with contextlib.suppress(OSError):
            if WINDOWS:
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def is_running(paths: Paths) -> bool:
    """Is a launcher holding the lock right now?"""
    probe = SingleInstance(paths.lock)
    if probe.acquire():
        probe.release()
        return False
    return True


# ── kill-on-close job object (Windows) ────────────────


class KillOnCloseJob:
    """A Windows job object that ends its processes when this process goes away.

    On other systems this does nothing (the launcher is a Windows program; elsewhere it only runs in
    tests, which stop their children themselves).
    """

    _KILL_ON_JOB_CLOSE = 0x2000
    _EXTENDED_LIMIT_INFORMATION = 9

    def __init__(self) -> None:
        self._handle = None
        self._kernel32 = None
        if not WINDOWS:
            return
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
            )]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", BasicLimits),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = self._KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            handle, self._EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            kernel32.CloseHandle(handle)
            return
        self._handle = handle
        self._kernel32 = kernel32

    @property
    def active(self) -> bool:
        return self._handle is not None

    def assign(self, process: subprocess.Popen) -> bool:
        """Put a child (and everything it starts from now on) into the job."""
        if self._handle is None or self._kernel32 is None:
            return False
        return bool(self._kernel32.AssignProcessToJobObject(self._handle, int(process._handle)))  # type: ignore[attr-defined]

    def terminate(self) -> None:
        """End every process still in the job."""
        if self._handle is not None and self._kernel32 is not None:
            self._kernel32.TerminateJobObject(self._handle, 1)

    def close(self) -> None:
        handle, self._handle = self._handle, None
        if handle is not None and self._kernel32 is not None:
            self._kernel32.CloseHandle(handle)


# ── the services ──────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    name: str  # "task-server" / "ws-gateway" / "iroh-bridge": also the log file name
    title: str  # for people
    module: str  # python -m <module>


SERVICE_SPECS = (
    ServiceSpec("task-server", "task service", "task_server"),
    ServiceSpec("ws-gateway", "gateway", "voice_gateway.ws_server"),
)

# The remote service (iroh): the iPhone reaches the gateway through it away from home. Not one of
# SERVICE_SPECS, because Ahoy works without it: see :mod:`ahoy_launcher.remote`. None = never started.
REMOTE_SPEC: ServiceSpec | None = ServiceSpec("iroh-bridge", "remote service", "voice_gateway.iroh_bridge")


def interpreter_args() -> list[str]:
    """The interpreter the services run with: the one running the launcher, with the same isolation."""
    args = [sys.executable]
    if sys.flags.isolated:
        args.append("-I")
    return args


def service_env(paths: Paths, spec: ServiceSpec, version: str, build: str,
                base: Mapping[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    # Where the services look for .env and data/ (voice_gateway.config, task_server.config).
    env["SPEECH2AGENT_ROOT"] = str(paths.root)
    env["AHOY_LOG_FILE"] = str(paths.log_file(spec.name))
    env["AHOY_SERVICE_VERSION"] = version
    env["AHOY_SERVICE_BUILD"] = build
    return env


class Service:
    """One running service process."""

    def __init__(self, spec: ServiceSpec, process: subprocess.Popen) -> None:
        self.spec = spec
        self.process = process

    @property
    def pid(self) -> int:
        return self.process.pid

    def alive(self) -> bool:
        return self.process.poll() is None

    @property
    def exit_code(self) -> int | None:
        return self.process.poll()


def start_service(paths: Paths, spec: ServiceSpec, *, version: str, build: str,
                  job: KillOnCloseJob | None = None, argv: list[str] | None = None,
                  base_env: Mapping[str, str] | None = None) -> Service:
    """Start one service. Its early output (before it opens its own log) goes to ``*.start.log``."""
    paths.logs.mkdir(parents=True, exist_ok=True)
    command = argv if argv is not None else [*interpreter_args(), "-m", spec.module]
    kwargs: dict = {}
    if WINDOWS:
        # A process group of its own: Ctrl+C in the launcher window does not hit the service directly
        # (the launcher stops it in order), and Ctrl+Break can be sent to it alone.
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
    else:
        kwargs["start_new_session"] = True
    with open(paths.start_log_file(spec.name), "wb") as early:
        process = subprocess.Popen(
            command, cwd=str(paths.root), env=service_env(paths, spec, version, build, base_env),
            stdin=subprocess.DEVNULL, stdout=early, stderr=subprocess.STDOUT, **kwargs,
        )
    if job is not None:
        job.assign(process)
    return Service(spec, process)


def _ask_to_stop(service: Service) -> None:
    with contextlib.suppress(OSError, ValueError):
        if WINDOWS:
            service.process.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
        else:
            service.process.send_signal(signal.SIGINT)


def kill_tree(pid: int) -> None:
    """End a process and everything it started. A process that is already gone is not an error."""
    if WINDOWS:
        root = os.environ.get("SystemRoot") or r"C:\Windows"
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                [os.path.join(root, "System32", "taskkill.exe"), "/PID", str(pid), "/T", "/F"],
                capture_output=True, timeout=15, check=False, stdin=subprocess.DEVNULL,
            )
        return
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGKILL)


def pid_alive(pid: int) -> bool:
    """Is this process still there?"""
    if pid <= 0:
        return False
    if WINDOWS:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            return kernel32.WaitForSingleObject(handle, 0) == 0x00000102  # WAIT_TIMEOUT: not finished
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def stop_services(services: list[Service], job: KillOnCloseJob | None = None, *,
                  grace: float = STOP_GRACE_SECONDS, sleep: Callable[[float], None] = time.sleep) -> dict[str, str]:
    """Stop every service and whatever it started. Returns how each one ended: clean / forced / gone."""
    result: dict[str, str] = {}
    waiting = []
    for service in services:
        if service.alive():
            _ask_to_stop(service)
            waiting.append(service)
        else:
            result[service.spec.name] = "gone"
    deadline = time.monotonic() + grace
    while waiting and time.monotonic() < deadline:
        for service in list(waiting):
            if not service.alive():
                result[service.spec.name] = "clean"
                waiting.remove(service)
        if waiting:
            sleep(0.2)
    for service in waiting:
        kill_tree(service.pid)
        with contextlib.suppress(subprocess.TimeoutExpired):
            service.process.wait(timeout=10)
        result[service.spec.name] = "forced"
    if job is not None:
        # Whatever a service left behind (an agent still running a command).
        job.terminate()
    for service in services:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            service.process.wait(timeout=5)
    return result


# ── are they up? ──────────────────────────────────────


def port_open(host: str, port: int, timeout: float = 1.0) -> bool:
    """Does something accept connections on this port?"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_host(bind_host: str) -> str:
    """The address to test a listener on: a service bound to every address answers on loopback."""
    host = (bind_host or "").strip()
    return "127.0.0.1" if host in ("", "0.0.0.0", "::", "localhost") else host


def task_health(port: int, timeout: float = 3.0) -> dict | None:
    """``GET /health`` of the task server, or None when it does not answer properly."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=timeout) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return data if isinstance(data, dict) and data.get("ok") else None


# ── state of the running launcher, stop/restart requests ──


def write_state(paths: Paths, services: list[Service], extra: Mapping[str, object] | None = None) -> None:
    state = {
        "launcher_pid": os.getpid(),
        "services": {service.spec.name: service.pid for service in services},
        "started_at": int(time.time()),
    }
    state.update(extra or {})
    paths.run.mkdir(parents=True, exist_ok=True)
    tmp = paths.state.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, paths.state)


def read_state(paths: Paths) -> dict:
    try:
        data = json.loads(paths.state.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def clear_state(paths: Paths) -> None:
    for path in (paths.state, paths.stop_request, paths.restart_request, paths.show_request):
        with contextlib.suppress(OSError):
            path.unlink()


def take_request(path: Path) -> bool:
    """True once when the request file is there (and removes it)."""
    try:
        path.unlink()
    except OSError:
        return False
    return True


def leave_request(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(int(time.time())), encoding="utf-8")


def request_stop(paths: Paths, *, timeout: float = STOP_REQUEST_TIMEOUT,
                 sleep: Callable[[float], None] = time.sleep) -> str:
    """Ask the running launcher to stop and wait for it.

    Returns ``not_running``, ``stopped`` (it stopped by itself) or ``forced`` (it did not react in
    time and was ended together with the services).
    """
    if not is_running(paths):
        with contextlib.suppress(OSError):
            paths.stop_request.unlink()
        return "not_running"
    state = read_state(paths)
    leave_request(paths.stop_request)
    deadline = time.monotonic() + timeout
    launcher = state.get("launcher_pid")
    while time.monotonic() < deadline:
        if not is_running(paths):
            # The lock is released just before the launcher exits; wait for the process itself, so
            # that whoever asked (the uninstaller) can remove its files right away.
            if isinstance(launcher, int) and launcher != os.getpid():
                gone = time.monotonic() + 10
                while pid_alive(launcher) and time.monotonic() < gone:
                    sleep(0.1)
            return "stopped"
        sleep(0.3)
    pids = [state.get("launcher_pid"), *(state.get("services") or {}).values()]
    for pid in pids:
        if isinstance(pid, int) and pid > 0 and pid != os.getpid():
            kill_tree(pid)
    with contextlib.suppress(OSError):
        paths.stop_request.unlink()
    return "forced"


def tail(path: Path, lines: int = 25, *, hide: tuple[str, ...] = ()) -> list[str]:
    """The last lines of a log file, with secrets blanked out."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 64 * 1024))
            text = handle.read().decode("utf-8", "replace")
    except OSError:
        return []
    for secret in hide:
        if secret:
            text = text.replace(secret, "***")
    # The services colour their log lines; the escape codes would only be noise here.
    text = _ANSI.sub("", text)
    return text.splitlines()[-lines:]
