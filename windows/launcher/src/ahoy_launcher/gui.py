# SPDX-License-Identifier: AGPL-3.0-only
"""``ahoy_launcher gui``: Ahoy with a window and a tray icon. What the "Ahoy" Start Menu entry runs.

    pythonw.exe -I -m ahoy_launcher gui                 start Ahoy and open the window
    pythonw.exe -I -m ahoy_launcher gui --background    start Ahoy with only the tray icon (start at sign-in)

How the pieces fit:

- The Start Menu entry runs ``pythonw.exe``, which has no console window. It only decides what to
  do (:func:`bootstrap`): if Ahoy is already running it asks that copy to show its window and
  exits; otherwise it starts ``python.exe`` *with a console that has no window* and exits. That
  second process is Ahoy. The services it starts share its invisible console, so they can be asked
  to stop the way Ctrl+Break would, and nothing they run (the agent's commands) flashes a console
  window either.
- That process runs the state (:mod:`control`), the page server (:mod:`uiserver`), the window
  (:mod:`window`) and the tray icon (:mod:`tray`).
- Closing the window leaves Ahoy running: only Stop (services) and Quit (everything) stop things.
  The first time the window is closed, a notice at the tray icon says so.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import traceback
from pathlib import Path

from . import app, autostart, control, folders, notify, pairpage, procs, strings, tray, uiserver, window

STATE_UI = "ui"  # in state.json: the running launcher has a window to show


def icon_path() -> Path | None:
    """``ahoy.ico``: next to the bundled Python in an install, in the repository otherwise."""
    here = Path(__file__).resolve()
    candidates = [Path(sys.prefix).parent / "ahoy.ico", Path(sys.prefix) / "ahoy.ico"]
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "installer" / "ahoy.ico")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def message_box(text: str, title: str = "Ahoy") -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)  # type: ignore[attr-defined]
    except Exception:
        pass


def console_note() -> str:
    """For the log: does this process have a console, and can anybody see it?

    The services are asked to stop through the console they share with the launcher, so there must
    be one; and it must not have a window.
    """
    if os.name != "nt":
        return "Console: not Windows."
    try:
        import ctypes

        attached = bool(ctypes.windll.kernel32.GetConsoleCP())  # type: ignore[attr-defined]
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()  # type: ignore[attr-defined]
        if not hwnd:
            shown = "none"
        else:
            shown = "VISIBLE" if ctypes.windll.user32.IsWindowVisible(hwnd) else "hidden"  # type: ignore[attr-defined]
        return f"Console: attached={'yes' if attached else 'NO'}, window={shown}."
    except Exception as exc:
        return f"Console: could not tell ({exc.__class__.__name__})."


def _allow_foreground() -> None:
    """Let the running Ahoy bring its window to the front (this process was started by the user)."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(0xFFFFFFFF)  # type: ignore[attr-defined]
    except Exception:
        pass


def _already_running(args: argparse.Namespace, ctx: app.Context, lang: str) -> int:
    if procs.read_state(ctx.paths).get(STATE_UI):
        if not args.background:
            _allow_foreground()
            procs.leave_request(ctx.paths.show_request)
        return app.EXIT_OK
    message_box(strings.text(lang, "console_running"))
    return app.EXIT_ALREADY_RUNNING


def bootstrap(args: argparse.Namespace, ctx: app.Context) -> int:
    """In ``pythonw.exe``: show the running Ahoy, or start Ahoy in a console without a window."""
    lang = strings.detect_language()
    ctx.paths.run.mkdir(parents=True, exist_ok=True)
    if procs.is_running(ctx.paths):
        return _already_running(args, ctx, lang)
    python = Path(sys.executable).with_name("python.exe")
    command = [str(python)]
    if sys.flags.isolated:
        command.append("-I")
    command += ["-m", "ahoy_launcher", "gui"]
    if args.background:
        command.append("--background")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True,
        )
    except OSError as exc:
        message_box(f"Ahoy could not start ({exc.__class__.__name__}).")
        return app.EXIT_ERROR
    return app.EXIT_OK


def started_without_console() -> bool:
    """Is this ``pythonw.exe``, the interpreter the Start Menu entry uses?"""
    return os.name == "nt" and Path(sys.executable).name.lower() == "pythonw.exe"


def cmd_gui(args: argparse.Namespace, ctx: app.Context) -> int:
    if started_without_console():
        return bootstrap(args, ctx)
    return run(args, ctx)


def run(args: argparse.Namespace, ctx: app.Context) -> int:
    """Ahoy itself: runs until Quit."""
    lang = strings.detect_language()
    paths = ctx.paths
    if paths.ensure():
        app._restrict_folder(paths)
    lock = procs.SingleInstance(paths.lock)
    if not lock.acquire():
        return _already_running(args, ctx, lang)
    ctx.console.interactive = False
    ctx.console.copy_to(paths.logs / "launcher.log")
    ctx.open_browser = False
    if ctx.picker is folders.pick_folder:
        ctx.picker = lambda: folders.pick_folder_in_own_process(strings.text(lang, "dialog_title"))
    say = ctx.console.say
    say(f"Ahoy {ctx.build.label} (window)")
    say(console_note())
    code = app.EXIT_ERROR
    parts: dict = {}
    try:
        code = _run_locked(args, ctx, lang, parts)
    except KeyboardInterrupt:
        code = app.EXIT_OK
    except Exception:
        say("!! Ahoy hit an unexpected error:")
        for line in traceback.format_exc().replace(app._token(ctx) or "\x00", "***").splitlines():
            say("   " + line)
        message_box(strings.text(lang, "crash_body") + "\n" + str(paths.logs))
    finally:
        for name, close in (
            ("notifier", lambda part: part.stop()),
            ("controller", lambda part: part.shutdown()),
            ("window", lambda part: part.close()),
            ("tray", lambda part: part.stop()),
            ("server", lambda part: part.stop()),
        ):
            part = parts.get(name)
            if part is not None:
                try:
                    close(part)
                except Exception as exc:
                    say(f"!! closing the {name} failed: {exc.__class__.__name__}")
        if ctx.job is not None:
            ctx.job.terminate()
            ctx.job.close()
        pairpage.remove(paths.pairing_page)
        procs.clear_state(paths)
        lock.release()
        say("Ahoy has quit.")
        ctx.console.close_copy()
    return code


def approval_notifier(controller, server, view, icon_tray, lang: str, say) -> notify.Notifier:
    """The check for sessions that start waiting for approval while the window is closed or behind."""
    def show(notice: notify.Notice, title: str) -> None:
        def clicked() -> None:
            controller.focus_session(notice.session)
            view.open()

        heading, body = notify.notice_text(lambda key, **values: strings.text(lang, key, **values), notice, title)
        if icon_tray.notify(heading, body, on_click=clicked):
            say("Notice: a session needs approval.")   # not its title: launcher.log is kept on disk

    return notify.Notifier(
        running=lambda: controller.phase == "running",
        waiting=controller.waiting_requests,
        title_of=controller.sessions.title_of,
        attended=server.attended,
        enabled=lambda: controller.prefs.get("notify_approval"),
        show=show, log=say,
    )


def _run_locked(args: argparse.Namespace, ctx: app.Context, lang: str, parts: dict) -> int:
    paths = ctx.paths
    say = ctx.console.say
    procs.clear_state(paths)
    pairpage.remove(paths.pairing_page)

    controller = control.Controller(ctx, autostart=autostart.Autostart(), lang=lang)
    parts["controller"] = controller
    icon = icon_path()
    icon_bytes = None
    if icon is not None:
        try:
            icon_bytes = icon.read_bytes()
        except OSError:
            icon_bytes = None
    server = uiserver.UiServer(controller, lang=lang, icon=icon_bytes)
    parts["server"] = server
    server.start()
    view = window.AppWindow(server.window_url, paths.ui_profile, say)
    parts["window"] = view
    server.on_bye = view.note_bye
    controller.on_show = view.open
    controller.state_extra.update({STATE_UI: True, "ui_port": server.port})
    controller._write_state()
    say(f"Page server on 127.0.0.1:{server.port} (this computer only).")

    icon_tray = None
    if tray.available():
        def status_line() -> str:
            phase = controller.phase
            key = {"running": "tray_running", "failed": "tray_failed", "stopped": "tray_stopped",
                   "stopping": "tray_stopped"}.get(phase, "tray_starting")
            return strings.text(lang, key)

        icon_tray = tray.Tray(
            icon_path=icon,
            tooltip=status_line,
            menu=lambda: [
                (strings.text(lang, "tray_open"), view.open),
                (status_line(), None),
                ("", None),
                (strings.text(lang, "tray_quit"), lambda: controller.request("quit")),
            ],
            on_click=view.open,
            log=say,
        )
        parts["tray"] = icon_tray
        icon_tray.start()
        if icon_tray.added:
            parts["notifier"] = approval_notifier(controller, server, view, icon_tray, lang, say)
            controller.notify_supported = True
            parts["notifier"].start()

    controller.start_worker()
    controller.request("start")
    controller.recheck_agents()
    if not args.background:
        view.open()

    revision = -1
    while not controller.quit_event.wait(0.25):
        # A second start of "Ahoy": show the window, also while the services are still starting
        # (the controller looks for this file too, but only between two of its own jobs).
        if procs.take_request(paths.show_request):
            view.open()
        if icon_tray is not None and controller.revision != revision:
            revision = controller.revision
            icon_tray.refresh()
        if view.take_closed() and not controller.prefs.get("close_notice_shown"):
            # Said once: closing the window does not stop Ahoy.
            if icon_tray is not None and icon_tray.notify(
                strings.text(lang, "close_notice_title"), strings.text(lang, "close_notice_body")
            ):
                controller.prefs.set("close_notice_shown", True)
                say("First close of the window: said that Ahoy keeps running.")
    return app.EXIT_OK
