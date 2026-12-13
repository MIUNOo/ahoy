# SPDX-License-Identifier: AGPL-3.0-only
"""The Ahoy icon in the notification area (next to the clock). Windows only, through pywin32.

Left click (or a click on a notice): open the window. Right click: a menu with Open, a line that
says whether Ahoy is running, and Quit. The icon lives in a thread of its own with a hidden window
that receives its messages; other threads talk to it only by posting messages to that window.

When Windows has no notification area to put the icon in (a session without a desktop), ``start``
returns False and Ahoy runs without the icon; if Explorer restarts, the icon is added again.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path

MenuItems = list[tuple[str, Callable[[], None] | None]]
NOTICE_CLICK_SECONDS = 60.0


def available() -> bool:
    try:
        import win32api  # noqa: F401
        import win32con  # noqa: F401
        import win32gui  # noqa: F401
    except ImportError:
        return False
    return True


class Tray:
    CLASS_NAME = "AhoyTrayWindow"
    _count = 0

    def __init__(self, *, icon_path: Path | None, tooltip: Callable[[], str], menu: Callable[[], MenuItems],
                 on_click: Callable[[], None], log: Callable[[str], None]) -> None:
        self.icon_path = icon_path
        self.tooltip = tooltip
        self.menu = menu
        self.on_click = on_click
        self.log = log
        self.added = False
        self._hwnd = 0
        self._icon = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._notice: tuple[str, str] | None = None
        self._notice_click: tuple[Callable[[], None], float] | None = None  # what a click on the notice does
        self._actions: dict[int, Callable[[], None]] = {}

    # ── from other threads ────────────────────────────

    def start(self, timeout: float = 10.0) -> bool:
        self._thread = threading.Thread(target=self._run, name="ahoy-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout)
        return self.added

    def _post(self, message: int) -> None:
        if not self._hwnd:
            return
        try:
            import win32gui

            win32gui.PostMessage(self._hwnd, message, 0, 0)
        except Exception:
            pass

    def refresh(self) -> None:
        """The text under the mouse changed."""
        self._post(self._WM_REFRESH)

    def notify(self, title: str, body: str, on_click: Callable[[], None] | None = None) -> bool:
        """Show a notice at the icon. False when there is no icon to show it at.

        ``on_click`` is what a click on this notice does (for the next minute); without it, and for
        a click on the icon itself, the window opens.
        """
        if not self.added:
            return False
        self._notice_click = (on_click, time.monotonic()) if on_click is not None else None
        self._notice = (title, body)
        self._post(self._WM_NOTICE)
        return True

    def stop(self) -> None:
        import contextlib

        with contextlib.suppress(Exception):
            import win32con

            self._post(win32con.WM_CLOSE)
        if self._thread is not None:
            self._thread.join(5)

    # ── the tray thread ───────────────────────────────

    _WM_ICON = 0x0400 + 20  # WM_USER + 20: messages from the icon
    _WM_REFRESH = 0x0400 + 21
    _WM_NOTICE = 0x0400 + 22
    _NIN_BALLOONUSERCLICK = 0x0400 + 5

    def _data(self, flags: int, *extra):
        return (self._hwnd, 0, flags, self._WM_ICON, self._icon, self.tooltip()[:120], *extra)

    def _add(self) -> None:
        import win32gui

        try:
            win32gui.Shell_NotifyIcon(
                win32gui.NIM_ADD, self._data(win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP)
            )
            self.added = True
            self.log("Tray icon added.")
        except Exception as exc:
            self.added = False
            self.log(f"Tray icon not available here ({exc.__class__.__name__}); Ahoy runs without it.")

    def _run(self) -> None:
        try:
            import win32api
            import win32con
            import win32gui

            taskbar_created = win32gui.RegisterWindowMessage("TaskbarCreated")
            handlers = {
                win32con.WM_DESTROY: self._on_destroy,
                win32con.WM_COMMAND: self._on_command,
                self._WM_ICON: self._on_icon,
                self._WM_REFRESH: self._on_refresh,
                self._WM_NOTICE: self._on_notice,
                taskbar_created: self._on_taskbar_created,
            }
            # A class of its own for every icon: the class carries this object's message handlers.
            Tray._count += 1
            window_class = win32gui.WNDCLASS()
            window_class.hInstance = win32api.GetModuleHandle(None)
            window_class.lpszClassName = f"{self.CLASS_NAME}{Tray._count}"
            window_class.lpfnWndProc = handlers
            atom = win32gui.RegisterClass(window_class)
            self._hwnd = win32gui.CreateWindow(atom, "Ahoy", 0, 0, 0, 0, 0, 0, 0, window_class.hInstance, None)
            self._icon = self._load_icon()
            self._add()
        except Exception as exc:
            self.log(f"Tray icon not available here ({exc.__class__.__name__}); Ahoy runs without it.")
            self._ready.set()
            return
        self._ready.set()
        try:
            win32gui.PumpMessages()
        except Exception as exc:
            self.log(f"!! The tray icon stopped: {exc.__class__.__name__}")
        finally:
            self.added = False
            try:
                win32gui.UnregisterClass(atom, window_class.hInstance)
            except Exception:
                pass

    def _load_icon(self) -> int:
        import win32api
        import win32con
        import win32gui

        if self.icon_path is not None and self.icon_path.is_file():
            try:
                size = win32api.GetSystemMetrics(win32con.SM_CXSMICON) or 16
                return win32gui.LoadImage(
                    0, str(self.icon_path), win32con.IMAGE_ICON, size, size, win32con.LR_LOADFROMFILE
                )
            except Exception:
                pass
        return win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def _on_taskbar_created(self, hwnd, message, wparam, lparam):
        self._add()  # Explorer restarted: the icon is gone, put it back
        return 0

    def _on_refresh(self, hwnd, message, wparam, lparam):
        import win32gui

        if self.added:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_MODIFY, self._data(win32gui.NIF_TIP))
            except Exception:
                pass
        return 0

    def _on_notice(self, hwnd, message, wparam, lparam):
        import win32gui

        notice, self._notice = self._notice, None
        if notice and self.added:
            title, body = notice
            try:
                win32gui.Shell_NotifyIcon(
                    win32gui.NIM_MODIFY,
                    self._data(win32gui.NIF_INFO, body[:250], 10, title[:60], win32gui.NIIF_INFO),
                )
            except Exception as exc:
                self.log(f"Could not show the notice at the tray icon ({exc.__class__.__name__}).")
        return 0

    def _on_icon(self, hwnd, message, wparam, lparam):
        import win32con

        if lparam == self._NIN_BALLOONUSERCLICK:
            self._call(self.notice_action())
        elif lparam in (win32con.WM_LBUTTONUP, win32con.WM_LBUTTONDBLCLK):
            self._call(self.on_click)
        elif lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
            self._show_menu()
        return 0

    def notice_action(self) -> Callable[[], None]:
        """What a click on the notice that is showing does: its own action while it is fresh."""
        click, self._notice_click = self._notice_click, None
        if click is not None and time.monotonic() - click[1] < NOTICE_CLICK_SECONDS:
            return click[0]
        return self.on_click

    def _show_menu(self) -> None:
        import win32con
        import win32gui

        menu = win32gui.CreatePopupMenu()
        self._actions = {}
        try:
            for index, (label, action) in enumerate(self.menu()):
                identifier = 1000 + index
                if not label:
                    win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
                elif action is None:
                    win32gui.AppendMenu(menu, win32con.MF_STRING | win32con.MF_GRAYED, identifier, label)
                else:
                    win32gui.AppendMenu(menu, win32con.MF_STRING, identifier, label)
                    self._actions[identifier] = action
            x, y = win32gui.GetCursorPos()
            # Without this the menu does not close when the user clicks somewhere else.
            try:
                win32gui.SetForegroundWindow(self._hwnd)
            except Exception:
                pass
            win32gui.TrackPopupMenu(
                menu, win32con.TPM_LEFTALIGN | win32con.TPM_BOTTOMALIGN | win32con.TPM_RIGHTBUTTON,
                x, y, 0, self._hwnd, None,
            )
            win32gui.PostMessage(self._hwnd, win32con.WM_NULL, 0, 0)
        except Exception as exc:
            self.log(f"!! The tray menu could not be shown: {exc.__class__.__name__}")
        finally:
            try:
                win32gui.DestroyMenu(menu)
            except Exception:
                pass

    def _on_command(self, hwnd, message, wparam, lparam):
        action = self._actions.get(wparam & 0xFFFF)
        if action is not None:
            self._call(action)
        return 0

    def _call(self, action: Callable[[], None]) -> None:
        try:
            action()
        except Exception as exc:
            self.log(f"!! A tray action failed: {exc.__class__.__name__}")

    def _on_destroy(self, hwnd, message, wparam, lparam):
        import win32gui

        if self.added:
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self._hwnd, 0))
            except Exception:
                pass
            self.added = False
        win32gui.PostQuitMessage(0)
        return 0
