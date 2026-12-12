# SPDX-License-Identifier: AGPL-3.0-only
"""The Ahoy window: the launcher's page in a browser window without browser controls.

Microsoft Edge is part of Windows 10 and 11. Started with ``--app=<address>`` it shows one page in a
plain window: no tabs, no address bar. The window gets a browser profile of its own (in the
settings folder), so it is a process the launcher started and can find again, it remembers its size
and position, and the extensions and history of the user's own browser stay out of it. When Edge is
not found, the page opens in the default browser instead.

The address carries a one-time ticket (:mod:`ahoy_launcher.uiserver`); nothing else is passed.

``AHOY_UI_BROWSER_CMD`` (a JSON list) replaces the browser command; the address is appended. The
installer's smoke test uses it to stand in for a browser on a machine without a desktop.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from . import procs

ENV_BROWSER = "AHOY_UI_BROWSER_CMD"
WINDOW_SIZE = (470, 760)
WINDOW_TITLE = "Ahoy"  # the page's <title>: what the window is called
EDGE_WINDOW_CLASS = "Chrome_WidgetWin_1"
# A browser that ends this soon did not close its window: it passed the page to a copy of itself
# that was already running with the same profile.
HANDED_OVER_SECONDS = 5.0
EDGE_RELATIVE = ("Microsoft", "Edge", "Application", "msedge.exe")


def find_edge(environ: Mapping[str, str] | None = None) -> str | None:
    """The path of ``msedge.exe``, or None."""
    if os.name != "nt":
        return None
    env = os.environ if environ is None else environ
    candidates: list[str] = []
    try:
        import winreg

        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as key:
                    value, _ = winreg.QueryValueEx(key, None)
                    if isinstance(value, str):
                        candidates.append(value.strip('"'))
            except OSError:
                pass
    except ImportError:
        pass
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = (env.get(variable) or "").strip()
        if base:
            candidates.append(os.path.join(base, *EDGE_RELATIVE))
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def edge_command(edge: str, url: str, profile: Path) -> list[str]:
    width, height = WINDOW_SIZE
    return [
        edge,
        f"--app={url}",
        f"--user-data-dir={profile}",
        f"--window-size={width},{height}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-mode",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-features=Translate",
    ]


def _windows_of(pid: int | None) -> list[int]:
    """Visible top-level windows of a process; with ``None``, Edge windows that show the Ahoy page."""
    try:
        import win32gui
        import win32process
    except ImportError:
        return []
    found: list[int] = []

    def visit(hwnd, _):
        try:
            if not win32gui.IsWindowVisible(hwnd):
                return True
            if pid is not None:
                if win32process.GetWindowThreadProcessId(hwnd)[1] == pid:
                    found.append(hwnd)
            elif (win32gui.GetClassName(hwnd) == EDGE_WINDOW_CLASS
                  and win32gui.GetWindowText(hwnd) == WINDOW_TITLE):
                found.append(hwnd)
        except Exception:
            pass
        return True

    with contextlib.suppress(Exception):
        win32gui.EnumWindows(visit, None)
    return found


def _bring_to_front(hwnd: int) -> None:
    import win32con
    import win32gui

    with contextlib.suppress(Exception):
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        # Windows refuses when this process is not the one the user is working in. A tap on Alt
        # lifts that restriction; if it still fails the taskbar button flashes, which is fine.
        with contextlib.suppress(Exception):
            import win32api

            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
            win32gui.SetForegroundWindow(hwnd)


class AppWindow:
    def __init__(self, url: Callable[[], str], profile: Path, log: Callable[[str], None],
                 environ: Mapping[str, str] | None = None) -> None:
        self._url = url
        self.profile = profile
        self.log = log
        self._environ = os.environ if environ is None else environ
        self._process: subprocess.Popen | None = None
        self._started = 0.0
        self._handed_over = False  # the window belongs to an Edge we did not start
        self._lock = threading.Lock()
        self._closed = threading.Event()
        self.mode = ""  # how the last window was opened: edge / custom / browser

    def _command(self, url: str) -> tuple[list[str] | None, str]:
        raw = (self._environ.get(ENV_BROWSER) or "").strip()
        if raw:
            try:
                custom = json.loads(raw)
            except ValueError:
                custom = None
            if isinstance(custom, list) and custom and all(isinstance(part, str) for part in custom):
                return [*custom, url], "custom"
        edge = find_edge(self._environ)
        if edge:
            return edge_command(edge, url, self.profile), "edge"
        return None, "browser"

    def focus(self) -> bool:
        """Bring the window we opened to the front. False when there is none."""
        if os.name != "nt" or self.mode != "edge":
            return False
        process = self._process
        windows = _windows_of(process.pid) if process is not None and process.poll() is None else []
        if not windows and self._handed_over:
            windows = _windows_of(None)
        if not windows:
            return False
        for hwnd in windows:
            _bring_to_front(hwnd)
        return True

    def open(self) -> str:
        """Show the window: the existing one if there is one, otherwise a new one."""
        with self._lock:
            if self.focus():
                return "focused"
            self._closed.clear()
            url = self._url()
            command, mode = self._command(url)
            self.mode = mode
            if command is not None:
                try:
                    self.profile.mkdir(parents=True, exist_ok=True)
                    self._process = subprocess.Popen(
                        command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    )
                    self._started = time.monotonic()
                    self.log(f"Window opened ({mode}).")
                    return "opened"
                except OSError as exc:
                    self.log(f"!! Could not start the window ({mode}): {exc.__class__.__name__}")
            self._process = None
            self.mode = "browser"
            try:
                if os.name == "nt":
                    os.startfile(url)  # type: ignore[attr-defined]
                else:
                    import webbrowser

                    webbrowser.open(url)
                self.log("Window opened in the default browser.")
                return "browser"
            except Exception as exc:
                self.log(f"!! Could not open the default browser: {exc.__class__.__name__}")
                return "failed"

    def note_bye(self) -> None:
        """The page said it is going away (the window was closed)."""
        self._closed.set()

    def take_closed(self) -> bool:
        """True once after the window was closed (the page said so, or its process ended)."""
        process = self._process
        if process is not None and self.mode == "edge" and process.poll() is not None:
            self._process = None
            if time.monotonic() - self._started > HANDED_OVER_SECONDS:
                self._closed.set()
            else:
                self._handed_over = True
        if self._closed.is_set():
            self._closed.clear()
            return True
        return False

    def close(self) -> None:
        """Close the window we opened (Ahoy is quitting)."""
        process, self._process = self._process, None
        alive = process is not None and process.poll() is None
        if os.name == "nt" and self.mode == "edge":
            with contextlib.suppress(Exception):
                import win32con
                import win32gui

                for hwnd in _windows_of(process.pid) if alive else (_windows_of(None) if self._handed_over else []):
                    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        if not alive:
            return
        if os.name == "nt":
            deadline = time.monotonic() + 3
            while process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.1)
            if process.poll() is None:
                procs.kill_tree(process.pid)
        else:
            with contextlib.suppress(OSError):
                process.terminate()
