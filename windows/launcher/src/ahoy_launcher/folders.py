# SPDX-License-Identifier: AGPL-3.0-only
"""The folders the agent may work in (``ALLOWED_DIRS``), chosen on this computer.

This is a safety boundary. The only ways a folder gets into ``ALLOWED_DIRS`` here are a choice in
the native folder dialog, a path typed at this computer's keyboard (console launcher only), or a
command-line argument of the launcher. Nothing that arrives from the phone or the network reaches this module.

Every candidate goes through the same check the task server uses for its own list
(:func:`task_server.allowlist.check_addable`, on Windows the table in ``task_server.winpaths``):
drive roots, the profile folder, system folders, ``AppData`` and the like are refused; Documents,
Desktop and other wide folders need a second, explicit confirmation.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from task_server import allowlist

SEPARATOR = ";"

# Plain words for each refusal code of the allowlist.
REASONS = {
    allowlist.CODE_NOT_FOUND: "This folder does not exist (or its name is written in a form Ahoy does not accept).",
    allowlist.CODE_NOT_DIR: "This is a file, not a folder.",
    allowlist.CODE_NO_ACCESS: "Windows does not let your account open this folder.",
    allowlist.CODE_ROOT: (
        "This is a whole drive. The agent could then change every file on it. "
        "Choose the folder of one project instead."
    ),
    allowlist.CODE_HOME: (
        "This is your whole user folder (or a folder above it). It holds your documents, passwords "
        "and settings. Choose the folder of one project instead."
    ),
    allowlist.CODE_SYSTEM: (
        "This is a system folder (Windows, Program Files, another user's files, or similar). "
        "The agent must not work there."
    ),
    allowlist.CODE_SENSITIVE: (
        "This folder holds keys, passwords or program settings (for example AppData or .ssh). "
        "The agent must not work there."
    ),
    allowlist.CODE_AHOY: "This is the folder Ahoy itself is installed in. The agent must not work there.",
}
REASON_UNKNOWN = "Ahoy does not accept this folder."
REASON_SEPARATOR = (
    "The name of this folder contains a semicolon (;), which Ahoy uses to separate folders in its "
    "settings file. Rename the folder or choose another one."
)
REASON_NOT_STORABLE = (
    "The name of this folder contains characters that Ahoy's settings file cannot hold safely "
    "(for example ' #', quotes at the ends, or ${...}). Rename the folder or choose another one."
)
BROAD_WARNING = (
    "This is a wide folder (such as Documents, Desktop, Downloads, or a folder directly inside your "
    "user folder). The agent could read and change everything in it, not just one project."
)


@dataclass(frozen=True, slots=True)
class Verdict:
    """What the allowlist says about one candidate. ``path`` is the real path when it is accepted."""

    ok: bool
    path: str = ""
    broad: bool = False
    code: str = ""
    reason: str = ""


def check(raw: str) -> Verdict:
    """Run a candidate through the task server's allowlist check."""
    text = (raw or "").strip()
    try:
        resolved, warnings = allowlist.check_addable(text)
    except allowlist.AllowlistError as exc:
        return Verdict(False, text, False, exc.code, REASONS.get(exc.code, REASON_UNKNOWN))
    path = str(resolved)
    if SEPARATOR in path:
        return Verdict(False, path, False, "not_storable", REASON_SEPARATOR)
    return Verdict(True, path, "broad" in warnings)


def split(value: str) -> list[str]:
    """``ALLOWED_DIRS`` as the task server splits it."""
    return [part.strip() for part in (value or "").split(SEPARATOR) if part.strip()]


def join(paths: Iterable[str]) -> str:
    return SEPARATOR.join(paths)


def _same(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def add(current: list[str], path: str) -> list[str]:
    """``current`` plus ``path``, unless it is already there."""
    if any(_same(item, path) for item in current):
        return list(current)
    return [*current, path]


def remove(current: list[str], path: str) -> list[str]:
    return [item for item in current if not _same(item, path)]


def review(current: list[str]) -> list[tuple[str, Verdict]]:
    """Check the folders already in the settings (they may have been moved or deleted since)."""
    return [(item, check(item)) for item in current]


# ── the native dialog ─────────────────────────────────


class PickerUnavailable(Exception):
    """The folder dialog cannot be shown on this machine."""


def pick_folder(title: str = "Choose a project folder for Ahoy", initial: str | None = None) -> str | None:
    """Show the native "choose a folder" dialog. Returns None when the user cancels.

    Uses tkinter, which ships with the bundled Python; on Windows its ``askdirectory`` is the
    system's own folder dialog.
    """
    try:
        import tkinter
        from tkinter import filedialog
    except Exception as exc:  # no Tcl/Tk in this Python
        raise PickerUnavailable(str(exc)) from exc
    try:
        root = tkinter.Tk()
    except Exception as exc:  # no desktop session
        raise PickerUnavailable(str(exc)) from exc
    try:
        root.withdraw()
        # Otherwise the dialog can open behind the console window.
        root.attributes("-topmost", True)
        root.update()
        chosen = filedialog.askdirectory(
            parent=root, title=title, mustexist=True, initialdir=initial or os.path.expanduser("~")
        )
    except Exception as exc:
        raise PickerUnavailable(str(exc)) from exc
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    if not chosen:
        return None
    return os.path.normpath(chosen)


def pick_folder_in_own_process(title: str = "") -> str | None:
    """The same dialog, shown by a short-lived process of its own (``ahoy_launcher pick-folder``).

    The window launcher answers the page from several threads, and Tk must stay in one. A process per
    dialog keeps Tk out of the launcher altogether. Waits as long as the dialog is open.
    """
    import json
    import subprocess

    from . import procs

    command = [*procs.interpreter_args(), "-m", "ahoy_launcher", "pick-folder"]
    if title:
        command += ["--title", title]
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, check=False)
        answer = json.loads(done.stdout.decode("utf-8") or "null")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise PickerUnavailable(exc.__class__.__name__) from exc
    if not isinstance(answer, dict):
        raise PickerUnavailable(f"the dialog process ended with exit code {done.returncode}")
    if "unavailable" in answer:
        raise PickerUnavailable(str(answer["unavailable"]))
    chosen = answer.get("path")
    return chosen if isinstance(chosen, str) and chosen else None


Picker = Callable[[], str | None]
