# SPDX-License-Identifier: AGPL-3.0-only
""""Start at sign-in": one value under the current user's ``Run`` key. Off unless the user turns it on.

    HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run    Ahoy = "<pythonw.exe>" -I -m ahoy_launcher gui --background

Per user, no administrator rights. ``--background`` starts the services and the tray icon without
opening the window. The uninstaller deletes the value (``windows/installer/ahoy.iss``).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Ahoy"


def windowless_python() -> Path:
    """``pythonw.exe`` next to the running interpreter (the one that opens no console window)."""
    return Path(sys.executable).with_name("pythonw.exe")


def command() -> str:
    args = [str(windowless_python())]
    if sys.flags.isolated:
        args.append("-I")
    args += ["-m", "ahoy_launcher", "gui", "--background"]
    return subprocess.list2cmdline(args)


class Autostart:
    """The registry value. ``name`` is only changed by tests."""

    def __init__(self, name: str = VALUE_NAME) -> None:
        self.name = name
        self.supported = os.name == "nt"

    def value(self) -> str | None:
        if not self.supported:
            return None
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                found, kind = winreg.QueryValueEx(key, self.name)
        except OSError:
            return None
        return found if isinstance(found, str) else None

    def enabled(self) -> bool:
        return bool(self.value())

    def set(self, enabled: bool) -> bool:
        if not self.supported:
            return False
        import winreg

        try:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                if enabled:
                    winreg.SetValueEx(key, self.name, 0, winreg.REG_SZ, command())
                else:
                    try:
                        winreg.DeleteValue(key, self.name)
                    except FileNotFoundError:
                        pass
        except OSError:
            return False
        return True
