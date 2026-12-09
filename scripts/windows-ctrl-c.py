# SPDX-License-Identifier: AGPL-3.0-only
"""Ask a console program on Windows to stop, the way Ctrl+C in its window would.

    python scripts/windows-ctrl-c.py <pid> [<pid> ...]

Windows has no SIGTERM for console programs: ``taskkill`` without ``/F`` does nothing to them and
with ``/F`` it kills them outright (no clean shutdown). This script attaches to the target's console
and sends Ctrl+C to it, so the Ahoy services close their connections and flush their files.

It reaches every process attached to that console, so the target should have a console of its own
(``Start-Process`` without ``-NoNewWindow`` gives it one). Exit code 0 = the event was sent to every
pid; it does not wait for the processes to exit. Used by ``scripts/windows-smoke.ps1``.
"""

from __future__ import annotations

import sys
import time

CTRL_C_EVENT = 0


def send_ctrl_c(pid: int) -> bool:
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.FreeConsole()
    if not kernel32.AttachConsole(pid):
        print(f"pid {pid}: cannot attach to its console (Windows error {ctypes.get_last_error()})")  # type: ignore[attr-defined]
        return False
    try:
        # This process is now on that console too: ignore the Ctrl+C we are about to send.
        kernel32.SetConsoleCtrlHandler(None, True)
        if not kernel32.GenerateConsoleCtrlEvent(CTRL_C_EVENT, 0):
            return False
        time.sleep(0.5)  # let the event be delivered before we detach
        return True
    finally:
        kernel32.FreeConsole()
        kernel32.SetConsoleCtrlHandler(None, False)


def main(argv: list[str]) -> int:
    if sys.platform != "win32":
        print("This script is for Windows. Elsewhere use: kill -INT <pid>")
        return 2
    if not argv or not all(arg.isdigit() for arg in argv):
        print(__doc__)
        return 2
    results = [send_ctrl_c(int(arg)) for arg in argv]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
