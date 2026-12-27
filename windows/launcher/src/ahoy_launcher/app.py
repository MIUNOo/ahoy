# SPDX-License-Identifier: AGPL-3.0-only
"""The launcher itself: what the "Ahoy" entry in the Start Menu runs.

    python -m ahoy_launcher                 start Ahoy in this console window (the diagnostic entry)
    pythonw -m ahoy_launcher gui            start Ahoy with its window and tray icon (see gui.py)
    python -m ahoy_launcher pair            show the pairing code again
    python -m ahoy_launcher folders         change the folders the agent may work in
    python -m ahoy_launcher stop            stop a running Ahoy
    python -m ahoy_launcher status          is it running? (exit code 0 = yes and healthy)
    python -m ahoy_launcher selfcheck       can this bundle load everything it needs?

``run --no-ui`` is the mode for automated tests: no dialogs, no key presses, no browser, never waits
for Enter. Folders are given with ``--folder`` and still go through the allowlist check.

Rules this file keeps:

- The window never closes on an error. Whatever went wrong is printed, with the last lines of the
  log, and the launcher waits for a key.
- The connection secret is never printed, except when the user asks for the code in the terminal.
- A folder gets into ``ALLOWED_DIRS`` only through :mod:`ahoy_launcher.folders`.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace

from . import agents, envfile, folders, pairpage, procs, remote
from .paths import BuildInfo, Paths, announce_install_dir, build_info, default_paths, install_dir

START_TIMEOUT_SECONDS = 150.0
POLL_SECONDS = 0.25

EXIT_OK = 0
EXIT_ALREADY_RUNNING = 1
EXIT_FOLDER_REFUSED = 2
EXIT_SERVICE_FAILED = 3
EXIT_ERROR = 4


# ── talking to the person at the computer ─────────────


class Console:
    """Printing, questions and key presses. ``interactive=False``: never waits for the user."""

    def __init__(self, *, interactive: bool = True, out=None) -> None:
        self.interactive = interactive
        self._out = out
        self._copy = None

    def copy_to(self, path) -> None:
        """Also write everything said to a file (``logs\\launcher.log``, started afresh each run)."""
        try:
            self._copy = open(path, "w", encoding="utf-8", errors="replace", buffering=1)
        except OSError:
            self._copy = None

    def close_copy(self) -> None:
        copy, self._copy = self._copy, None
        if copy is not None:
            try:
                copy.close()
            except OSError:
                pass

    @property
    def out(self):
        return self._out if self._out is not None else sys.stdout

    def say(self, text: str = "") -> None:
        if self._copy is not None:
            try:
                self._copy.write(f"{time.strftime('%H:%M:%S')} {text}\n")
            except (OSError, ValueError):
                pass
        try:
            print(text, file=self.out, flush=True)
        except UnicodeEncodeError:
            print(text.encode("ascii", "replace").decode("ascii"), file=self.out, flush=True)
        except (OSError, ValueError):
            pass

    def ask(self, prompt: str) -> str:
        if not self.interactive:
            return ""
        try:
            self.say(prompt)
            return input("> ").strip()
        except (EOFError, OSError):
            return ""

    def confirm_word(self, prompt: str, word: str = "yes") -> bool:
        return self.ask(prompt).lower() == word

    def pause(self, text: str = "Press Enter to close this window.") -> None:
        if not self.interactive:
            return
        try:
            self.say("")
            input(text)
        except (EOFError, OSError, KeyboardInterrupt):
            pass

    def key(self) -> str | None:
        """A key that was pressed since the last call, lower case; None when there is none."""
        if not self.interactive or os.name != "nt":
            return None
        try:
            import msvcrt

            if not msvcrt.kbhit():  # type: ignore[attr-defined]
                return None
            char = msvcrt.getwch()  # type: ignore[attr-defined]
            if char in ("\x00", "\xe0"):  # arrow and function keys come as two characters
                msvcrt.getwch()  # type: ignore[attr-defined]
                return None
            return char.lower()
        except Exception:
            return None


def _quiet_library_logging() -> None:
    """The service modules the launcher borrows log through structlog; keep that off the screen."""
    try:
        import structlog

        structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.CRITICAL))
    except Exception:
        pass


def _prepare_output() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError, OSError):
            pass


# ── context shared by the steps ───────────────────────


@dataclass
class Context:
    paths: Paths
    console: Console
    build: BuildInfo
    picker: Callable[[], str | None] = folders.pick_folder
    open_browser: bool = True
    job: procs.KillOnCloseJob | None = None
    services: list[procs.Service] = field(default_factory=list)
    detect: Callable[..., list[agents.AgentReport]] = agents.detect
    network_category: Callable[[], str] = lambda: network_categories()
    sleep: Callable[[float], None] = time.sleep
    start_timeout: float = START_TIMEOUT_SECONDS
    told_idle: bool = False
    remote: remote.RemoteService = field(init=False)

    def __post_init__(self) -> None:
        self.remote = remote.RemoteService(self.paths, version=self.build.version, build=self.build.build)

    def running_services(self) -> list[procs.Service]:
        """Every process there is to stop and to name in the state file, the remote service included."""
        return [*self.services, *self.remote.processes()]

    def settings(self) -> dict[str, str]:
        return envfile.read(self.paths.env_file)


# ── folders ───────────────────────────────────────────


def current_folders(ctx: Context) -> list[str]:
    return folders.split(ctx.settings().get(envfile.KEY_ALLOWED_DIRS, ""))


def _store_folders(ctx: Context, items: list[str]) -> bool:
    try:
        envfile.set_values(ctx.paths.env_file, {envfile.KEY_ALLOWED_DIRS: folders.join(items)})
    except envfile.EnvValueError:
        ctx.console.say("  " + folders.REASON_NOT_STORABLE)
        return False
    return True


def add_folder(ctx: Context, raw: str, *, confirm_broad: Callable[[str], bool]) -> bool:
    """Check one candidate and store it. Prints the verdict. True when it is in the list afterwards."""
    say = ctx.console.say
    verdict = folders.check(raw)
    if not verdict.ok:
        say(f"  Refused: {raw}")
        say(f"  {verdict.reason}")
        return False
    if verdict.broad:
        say(f"  {verdict.path}")
        say(f"  {folders.BROAD_WARNING}")
        if not confirm_broad(verdict.path):
            say("  Not added.")
            return False
    items = current_folders(ctx)
    updated = folders.add(items, verdict.path)
    if updated == items:
        say(f"  Already in the list: {verdict.path}")
        return True
    if not _store_folders(ctx, updated):
        return False
    say(f"  Added: {verdict.path}")
    return True


def _pick(ctx: Context) -> str | None:
    """The folder dialog; when it cannot be shown, a typed path (still a choice made at this computer)."""
    try:
        return ctx.picker()
    except folders.PickerUnavailable:
        typed = ctx.console.ask(
            "The folder dialog is not available. Type the full path of the folder (empty = cancel):"
        )
        return typed or None


def _confirm_broad_interactive(ctx: Context) -> Callable[[str], bool]:
    def confirm(path: str) -> bool:
        return ctx.console.confirm_word(f'  To allow the agent to work in ALL of "{path}", type yes and press Enter:')

    return confirm


def show_folders(ctx: Context) -> list[str]:
    say = ctx.console.say
    items = current_folders(ctx)
    if not items:
        say("  (none: the agent cannot work anywhere yet)")
        return items
    for index, (item, verdict) in enumerate(folders.review(items), 1):
        say(f"  {index}. {item}")
        if not verdict.ok:
            say(f"     !! Problem with this folder: {verdict.reason}")
    return items


def manage_folders(ctx: Context) -> bool:
    """The "Ahoy folders" menu. Returns True when the list changed."""
    say = ctx.console.say
    before = current_folders(ctx)
    while True:
        say("")
        say("Folders the agent may work in:")
        items = show_folders(ctx)
        choice = ctx.console.ask("Type A to add a folder, R to remove one, or just Enter when done:").lower()
        if choice == "a":
            chosen = _pick(ctx)
            if chosen:
                add_folder(ctx, chosen, confirm_broad=_confirm_broad_interactive(ctx))
        elif choice == "r" and items:
            number = ctx.console.ask("Number of the folder to remove (empty = cancel):")
            if number.isdigit() and 1 <= int(number) <= len(items):
                gone = items[int(number) - 1]
                if _store_folders(ctx, folders.remove(items, gone)):
                    say(f"  Removed: {gone}")
        else:
            break
    return current_folders(ctx) != before


def first_run_folders(ctx: Context) -> None:
    """No folder yet: explain, then let the user pick with the folder dialog."""
    say = ctx.console.say
    say("")
    say("Choose the project folder the agent may work in.")
    say("  The agent can read and change files only inside the folders you choose here.")
    say("  Pick the folder of one project, not a whole drive or your Documents folder.")
    say("  A folder dialog opens now (it may appear behind this window).")
    while True:
        chosen = _pick(ctx)
        if not chosen:
            break
        add_folder(ctx, chosen, confirm_broad=_confirm_broad_interactive(ctx))
        if ctx.console.ask("Add another folder? Type y for yes, or just Enter for no:").lower() not in ("y", "yes"):
            break
    if not current_folders(ctx):
        say("")
        say("  No folder was chosen. Ahoy starts anyway, but the agent cannot work anywhere")
        say("  until you add a folder (press F in this window).")


# ── network notes ─────────────────────────────────────


def network_categories() -> str:
    """Windows' category of the connected networks ("Private", "Public", ...), best effort."""
    if os.name != "nt":
        return ""
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    try:
        done = subprocess.run(
            [
                os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
                "-NoProfile", "-NonInteractive", "-Command",
                "(Get-NetConnectionProfile | ForEach-Object { $_.NetworkCategory }) -join ','",
            ],
            capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode("ascii", "replace").strip()


def firewall_notes(ctx: Context, ws_port: int) -> None:
    say = ctx.console.say
    say("")
    say("Windows Firewall")
    say('  The first time, Windows may ask whether "Python" may accept connections: choose Allow')
    say("  for private networks. Ahoy cannot add the firewall rule itself (it runs without")
    say("  administrator rights). If Windows never asked and the phone cannot connect, open")
    say("  PowerShell as administrator and run:")
    say(
        f'    New-NetFirewallRule -DisplayName "Ahoy gateway" -Direction Inbound -Protocol TCP '
        f"-LocalPort {ws_port} -Action Allow -Profile Private"
    )
    try:
        categories = ctx.network_category()
    except Exception:
        categories = ""
    if "public" in categories.lower():
        say("  !! Windows treats a network you are connected to as PUBLIC. On a public network the")
        say("  !! phone cannot reach this computer. If this is your home or office Wi-Fi, set it to")
        say("  !! Private: Settings > Network & internet > Wi-Fi > (your network) > Private network.")


# ── starting and stopping ─────────────────────────────


def _token(ctx: Context) -> str:
    return envfile.effective(ctx.settings(), envfile.KEY_TOKEN)


def _ports(ctx: Context) -> tuple[int, int, str]:
    values = ctx.settings()
    return (
        envfile.port(values, envfile.KEY_TASK_PORT, envfile.DEFAULT_TASK_PORT),
        envfile.port(values, envfile.KEY_WS_PORT, envfile.DEFAULT_WS_PORT),
        envfile.effective(values, envfile.KEY_WS_HOST, "0.0.0.0"),
    )


_PORT_BUSY_MARKS = ("10048", "address already in use", "only one usage of each socket address", "errno 98", "errno 48")


def show_log_tails(ctx: Context, service_name: str) -> None:
    say = ctx.console.say
    hide = (_token(ctx),)
    for path in (ctx.paths.log_file(service_name), ctx.paths.start_log_file(service_name)):
        lines = procs.tail(path, hide=hide)
        if not lines:
            continue
        say(f"  Last lines of {path}:")
        for line in lines:
            say("    | " + line)
        joined = "\n".join(lines).lower()
        if any(mark in joined for mark in _PORT_BUSY_MARKS):
            say("  -> A port Ahoy needs is used by another program. Close that program (or another")
            say("     copy of Ahoy) and try again.")


def stop_all(ctx: Context) -> None:
    services = ctx.running_services()
    if not services:
        return
    results = procs.stop_services(services, ctx.job, sleep=ctx.sleep)
    for service in services:
        how = results.get(service.spec.name, "gone")
        words = {"clean": "stopped", "forced": "did not stop in time and was ended", "gone": "was not running"}[how]
        ctx.console.say(f"  The {service.spec.title} {words}.")
    ctx.services = []
    ctx.remote.stopped()
    procs.write_state(ctx.paths, [])


def start_all(ctx: Context) -> bool:
    """Start both services and wait until they answer. On failure everything is stopped again."""
    say = ctx.console.say
    task_port, ws_port, ws_host = _ports(ctx)
    busy = []
    if procs.port_open("127.0.0.1", task_port):
        busy.append((task_port, "task service", envfile.KEY_TASK_PORT))
    if procs.port_open(procs.probe_host(ws_host), ws_port):
        busy.append((ws_port, "gateway", envfile.KEY_WS_PORT))
    if busy:
        say("")
        for number, title, key in busy:
            say(f"!! Port {number} (needed by the {title}) is already used by another program.")
            say(f"   Find it with:  netstat -ano | findstr :{number}")
            say(f"   Close that program, or set another {key} in {ctx.paths.env_file}")
        return False

    say("")
    say("Starting Ahoy (the first start can take a minute) ...")
    ctx.services = [
        procs.start_service(ctx.paths, spec, version=ctx.build.version, build=ctx.build.build, job=ctx.job)
        for spec in procs.SERVICE_SPECS
    ]
    procs.write_state(ctx.paths, ctx.services, {"task_port": task_port, "ws_port": ws_port})

    deadline = time.monotonic() + ctx.start_timeout
    task_ready = gateway_ready = False
    health: dict | None = None
    while time.monotonic() < deadline:
        dead = [service for service in ctx.services if not service.alive()]
        if dead:
            say("")
            for service in dead:
                say(f"!! The {service.spec.title} stopped while starting (exit code {service.exit_code}).")
                show_log_tails(ctx, service.spec.name)
            stop_all(ctx)
            return False
        if not task_ready:
            health = procs.task_health(task_port)
            task_ready = health is not None
        if not gateway_ready:
            gateway_ready = procs.port_open(procs.probe_host(ws_host), ws_port)
        if task_ready and gateway_ready:
            break
        ctx.sleep(0.5)
    if not (task_ready and gateway_ready):
        say("")
        for ready, service in zip((task_ready, gateway_ready), ctx.services):
            if not ready:
                say(f"!! The {service.spec.title} did not answer within {int(ctx.start_timeout)} seconds.")
                show_log_tails(ctx, service.spec.name)
        stop_all(ctx)
        return False

    # Only now, and never waited for: a problem with it must not keep Ahoy from starting.
    ctx.remote.start(ctx.job)
    procs.write_state(ctx.paths, ctx.running_services(), {"task_port": task_port, "ws_port": ws_port})

    say("")
    say("Ahoy is running.")
    say(f"  task service  127.0.0.1:{task_port}   (this computer only)   pid {ctx.services[0].pid}")
    say(f"  gateway       port {ws_port}   (the phone connects here)   pid {ctx.services[1].pid}")
    if health is not None and "allowed_dirs" in health:
        say(f"  folders the agent may work in: {health['allowed_dirs']}")
    say(f"  log files     {ctx.paths.logs}   (launcher.log is a copy of this window)")
    return True


# ── pairing ───────────────────────────────────────────


def _link(ctx: Context, host: str | None = None):
    from voice_gateway import pair

    task_port, ws_port, ws_host = _ports(ctx)
    found = remote.peer(ctx.paths)
    return pair.build_link(token=_token(ctx), port=ws_port, bind_host=ws_host, host=host,
                           iroh=found.endpoint_id if found else None, relay=found.relay_url if found else None)


def show_pairing(ctx: Context, *, host: str | None = None, open_page: bool | None = None) -> bool:
    """Write the pairing page and open it. The secret is not printed."""
    from voice_gateway import pair

    say = ctx.console.say
    say("")
    try:
        link = _link(ctx, host)
    except pair.PairingError as exc:
        say(f"!! Cannot make a pairing code: {exc}")
        say(f"   (settings file: {ctx.paths.env_file})")
        return False
    page = pairpage.write(ctx.paths.pairing_page, link)
    say(f"Pairing code for {link.host}:{link.port}")
    if link.iroh:
        say("  It works on the same network, and away from home through the remote service.")
    else:
        say("  It works only on the same network: the remote service is not running.")
    say(f"  link (token hidden): {pair.redacted(link.url)}")
    say(f"  page: {page}")
    should_open = ctx.open_browser if open_page is None else open_page
    if should_open:
        if pairpage.open_in_browser(page):
            say("  The code is open in your browser. Scan it with the iPhone camera.")
            say("  It is a password: do not share it, and close the page when the phone is paired.")
        else:
            say("  Could not open the browser. Open the page above yourself, or draw the code in this")
            say("  window instead (press T).")
    elif ctx.console.interactive:
        say("  Press P to open the code in your browser.")
    return True


def show_pairing_in_terminal(ctx: Context, host: str | None = None) -> None:
    from voice_gateway import pair

    task_port, ws_port, ws_host = _ports(ctx)
    settings = SimpleNamespace(ws_auth_token=_token(ctx), ws_port=ws_port, ws_host=ws_host)
    ctx.console.say("")
    found = remote.peer(ctx.paths)
    pair.main(["--host", host] if host else [], settings=settings, out=ctx.console.out,
              iroh=found.endpoint_id if found else None, relay=found.relay_url if found else None)


# ── the "Ahoy" entry ──────────────────────────────────

MENU = "Keys:  P pairing code   T code in this window   F folders   L log folder   R restart   Q stop and quit"


def _open_log_folder(ctx: Context) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(ctx.paths.logs))  # type: ignore[attr-defined]
        else:
            ctx.console.say(f"  {ctx.paths.logs}")
    except OSError:
        ctx.console.say(f"  {ctx.paths.logs}")


def _report_agents(ctx: Context) -> None:
    say = ctx.console.say
    values = ctx.settings()
    say("")
    say("Looking for Claude Code and Codex ...")
    reports = ctx.detect(
        envfile.effective(values, "CLAUDE_BIN") or None, envfile.effective(values, "CODEX_BIN") or None
    )
    for line in agents.summary(reports):
        say(("  " + line) if line else "")


def _after_start(ctx: Context, *, first: bool = True) -> None:
    task_port, ws_port, ws_host = _ports(ctx)
    if first:
        firewall_notes(ctx, ws_port)
    ctx.remote.wait_for_id(sleep=ctx.sleep)  # so that the first code already carries it
    # The browser is opened once, at the first start; after a restart the page is only refreshed.
    show_pairing(ctx, open_page=None if first else False)
    ctx.console.say("")
    ctx.console.say("Keep this window open: closing it stops Ahoy.")
    if ctx.console.interactive:
        ctx.console.say(MENU)


def _restart(ctx: Context) -> bool:
    ctx.console.say("")
    ctx.console.say("Restarting ...")
    stop_all(ctx)
    _report_agents(ctx)
    if start_all(ctx):
        _after_start(ctx, first=False)
        return True
    return False


def _watch(ctx: Context) -> int:
    """The main loop: watch the services, the request files and the keyboard."""
    say = ctx.console.say
    running = bool(ctx.services)
    while True:
        if procs.take_request(ctx.paths.stop_request):
            say("")
            say("Stop requested.")
            return EXIT_OK
        if procs.take_request(ctx.paths.restart_request):
            running = _restart(ctx)
            if not running and not ctx.console.interactive:
                return EXIT_SERVICE_FAILED
        if running:
            dead = [service for service in ctx.services if not service.alive()]
            if dead:
                say("")
                for service in dead:
                    say(f"!! The {service.spec.title} stopped unexpectedly (exit code {service.exit_code}).")
                    show_log_tails(ctx, service.spec.name)
                stop_all(ctx)
                running = False
                if not ctx.console.interactive:
                    return EXIT_SERVICE_FAILED
            elif ctx.remote.poll(ctx.job, say):
                task_port, ws_port, _ = _ports(ctx)
                procs.write_state(ctx.paths, ctx.running_services(), {"task_port": task_port, "ws_port": ws_port})
        if not running and ctx.console.interactive and not ctx.told_idle:
            say("")
            say("Ahoy is NOT running. Press R to try again, F to change folders, L to open the log")
            say("folder, or Q to quit. This window stays open so you can read the messages above.")
            ctx.told_idle = True
        key = ctx.console.key()
        if key == "q":
            return EXIT_OK
        if key == "p":
            show_pairing(ctx)
        elif key == "t":
            show_pairing_in_terminal(ctx)
        elif key == "l":
            _open_log_folder(ctx)
        elif key == "f":
            if manage_folders(ctx):
                running = _restart(ctx)
            else:
                say(MENU)
            ctx.told_idle = False
        elif key == "r":
            ctx.told_idle = False
            running = _restart(ctx)
        ctx.sleep(POLL_SECONDS)


def _set_window_title(title: str) -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetConsoleTitleW(title)  # type: ignore[attr-defined]
    except Exception:
        pass


def cmd_run(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say
    if ctx.console.interactive:
        _set_window_title("Ahoy")
    created = ctx.paths.ensure()
    if created:
        _restrict_folder(ctx.paths)
    lock = procs.SingleInstance(ctx.paths.lock)
    if not lock.acquire():
        say("Ahoy is already running (look for the other Ahoy window).")
        say("To see the pairing code again, open the Ahoy window and press Show Code.")
        say("To stop it, choose Quit Ahoy in the Ahoy window, or press Q in its console window.")
        ctx.console.pause()
        return EXIT_ALREADY_RUNNING
    code = EXIT_ERROR
    ctx.console.copy_to(ctx.paths.logs / "launcher.log")
    try:
        code = _run_locked(args, ctx)
    except KeyboardInterrupt:
        code = EXIT_OK
    except Exception:
        say("")
        say("!! Ahoy hit an unexpected error:")
        for line in traceback.format_exc().replace(_token(ctx) or "\x00", "***").splitlines():
            say("   " + line)
        code = EXIT_ERROR
    finally:
        try:
            if ctx.running_services():
                say("")
                say("Stopping Ahoy ...")
            stop_all(ctx)
        except KeyboardInterrupt:
            if ctx.job is not None:
                ctx.job.terminate()
        finally:
            if ctx.job is not None:
                ctx.job.terminate()
                ctx.job.close()
            pairpage.remove(ctx.paths.pairing_page)
            procs.clear_state(ctx.paths)
            lock.release()
    if code == EXIT_OK:
        say("Ahoy has stopped.")
    else:
        say("")
        say(f"Ahoy stopped because of a problem (see above). Log files: {ctx.paths.logs}")
    ctx.console.close_copy()
    if code != EXIT_OK:
        ctx.console.pause()
    return code


def _restrict_folder(paths: Paths) -> None:
    try:
        from task_server.fsperm import restrict_to_user

        restrict_to_user(paths.root, directory=True)
    except Exception:
        pass


def _run_locked(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say
    say(f"Ahoy {ctx.build.label}")
    say(f"  settings and data: {ctx.paths.root}")
    if install_dir() is not None:
        say(f"  program: {install_dir()}")
    procs.clear_state(ctx.paths)
    pairpage.remove(ctx.paths.pairing_page)
    procs.write_state(ctx.paths, [])

    added = envfile.ensure_defaults(ctx.paths.env_file)
    if envfile.KEY_TOKEN in added:
        say("  First start: created the settings file and a new connection token.")
    values = ctx.settings()
    task_host = envfile.effective(values, envfile.KEY_TASK_HOST, envfile.LOOPBACK)
    if task_host not in (envfile.LOOPBACK, "localhost", "::1"):
        say(f"  !! {envfile.KEY_TASK_HOST} is {task_host}: the task service will be reachable from the network.")
        say(f"  !! Set it back to {envfile.LOOPBACK} in {ctx.paths.env_file} unless you know why it is there.")

    for raw in args.folder or []:
        confirm = (lambda path: True) if args.confirm_broad else (lambda path: False)
        if not add_folder(ctx, raw, confirm_broad=confirm):
            return EXIT_FOLDER_REFUSED
    if not current_folders(ctx) and ctx.console.interactive:
        first_run_folders(ctx)
    say("")
    say("Folders the agent may work in:")
    show_folders(ctx)

    _report_agents(ctx)

    ctx.job = procs.KillOnCloseJob()
    if start_all(ctx):
        _after_start(ctx)
    elif not ctx.console.interactive:
        return EXIT_SERVICE_FAILED
    return _watch(ctx)


# ── the other entries ─────────────────────────────────


def cmd_pair(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say
    if not ctx.paths.env_file.is_file():
        say('Ahoy has not been started yet. Start "Ahoy" from the Start Menu first.')
        ctx.console.pause()
        return EXIT_ERROR
    running = procs.is_running(ctx.paths)
    if not running:
        say('!! Ahoy is not running. The phone can only connect while it runs: start "Ahoy" first.')
    if args.terminal:
        show_pairing_in_terminal(ctx, args.host)
        ok = True
    else:
        ok = show_pairing(ctx, host=args.host, open_page=not args.no_open)
    ctx.console.pause()
    return EXIT_OK if ok else EXIT_ERROR


def cmd_folders(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say
    ctx.paths.ensure()
    envfile.ensure_defaults(ctx.paths.env_file)
    say("Ahoy: folders the agent may work in")
    say("  The agent can read and change files only inside these folders.")
    changed = manage_folders(ctx)
    if changed and procs.is_running(ctx.paths):
        procs.leave_request(ctx.paths.restart_request)
        say("")
        say("The running Ahoy is restarting its services to use the new list (see its window).")
    elif changed:
        say("")
        say("Saved. The new list is used the next time Ahoy starts.")
    ctx.console.pause()
    return EXIT_OK


def cmd_stop(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say if not args.quiet else (lambda text="": None)
    result = procs.request_stop(ctx.paths, timeout=args.timeout)
    say({
        "not_running": "Ahoy is not running.",
        "stopped": "Ahoy has stopped.",
        "forced": "Ahoy did not react in time and was ended.",
    }[result])
    if not args.quiet and result != "not_running":
        ctx.sleep(1.5)  # long enough to read before the window closes
    return EXIT_OK


def cmd_status(args: argparse.Namespace, ctx: Context) -> int:
    say = ctx.console.say
    if not procs.is_running(ctx.paths):
        say("Ahoy is not running.")
        return 1
    task_port, ws_port, ws_host = _ports(ctx)
    health = procs.task_health(task_port)
    gateway = procs.port_open(procs.probe_host(ws_host), ws_port)
    state = procs.read_state(ctx.paths)
    say(f"Ahoy is running (launcher pid {state.get('launcher_pid', '?')}).")
    say(f"  task service on 127.0.0.1:{task_port}: {'answers' if health else 'does NOT answer'}")
    say(f"  gateway on port {ws_port}: {'listening' if gateway else 'NOT listening'}")
    say(f"  remote service: {remote.state(ctx.paths)}")
    return EXIT_OK if (health and gateway) else 1


SELFCHECK_MODULES = (
    "voice_gateway.ws_server", "voice_gateway.vad", "voice_gateway.pair", "voice_gateway.iroh_bridge", "task_server.__main__",
    "task_server.runner", "task_server.allowlist", "onnxruntime", "numpy", "pydantic_core",
    "cryptography.hazmat.bindings._rust", "httptools", "websockets", "dotenv", "ssl", "sqlite3", "ctypes",
    "tkinter", "tkinter.filedialog",
    "ahoy_launcher.gui", "ahoy_launcher.uiserver", "ahoy_launcher.control", "ahoy_launcher.remote",
)
# Only on Windows: the tray icon and finding the window again, and iroh (importing it loads its DLL).
SELFCHECK_MODULES_WINDOWS = ("iroh", "win32api", "win32con", "win32gui", "win32process", "winreg")


def cmd_selfcheck(args: argparse.Namespace, ctx: Context) -> int:
    """Load everything the bundle needs once. Reads and writes no settings."""
    import importlib
    import tempfile

    # The services read .env from this folder when they are imported: point them at one that does
    # not exist, so the check depends on nothing but the bundle.
    os.environ["SPEECH2AGENT_ROOT"] = os.path.join(tempfile.gettempdir(), "ahoy-selfcheck-no-settings")
    say = ctx.console.say
    failed = []
    for name in (*SELFCHECK_MODULES, *(SELFCHECK_MODULES_WINDOWS if os.name == "nt" else ())):
        try:
            importlib.import_module(name)
        except Exception as exc:
            failed.append(name)
            say(f"FAIL import {name}: {exc.__class__.__name__}: {exc}")
    try:
        import numpy as np

        from voice_gateway.vad import VoiceActivityDetector

        list(VoiceActivityDetector().feed(np.zeros(3200, dtype=np.int16).tobytes()))
    except Exception as exc:
        failed.append("vad")
        say(f"FAIL voice detection model: {exc.__class__.__name__}: {exc}")
    try:
        import tkinter

        tkinter.Tcl().eval("info patchlevel")
    except Exception as exc:
        failed.append("tcl")
        say(f"FAIL Tcl (needed for the folder dialog): {exc.__class__.__name__}: {exc}")
    try:
        from . import uiserver

        page = uiserver.render_page(key="k", lang="zh", nonce="n")
        if "__" in page.split("<script", 1)[0] or 'id="app"' not in page:
            raise ValueError("the page template was not filled in")
    except Exception as exc:
        failed.append("page")
        say(f"FAIL the window's page: {exc.__class__.__name__}: {exc}")
    if os.name == "nt":
        from . import autostart

        if not autostart.windowless_python().is_file():
            failed.append("pythonw")
            say(f"FAIL {autostart.windowless_python().name} is not next to {sys.executable}")
        job = procs.KillOnCloseJob()
        if not job.active:
            failed.append("job")
            say("FAIL could not create a job object")
        job.close()
        # Ahoy does not include Claude Code: it is Anthropic's program, and the user installs their
        # own. The claude-agent-sdk wheel for Windows carries a copy; the build removes it, so an
        # installed program that still has one was not built by windows/build-installer.ps1. In a
        # virtual environment (a source checkout) the wheel's copy is there and is never used.
        try:
            import importlib.util

            spec = importlib.util.find_spec("claude_agent_sdk")
            if spec is None or not spec.origin:
                raise ValueError("the claude_agent_sdk package is missing")
            leftover = os.path.join(os.path.dirname(spec.origin), "_bundled")
            if not os.path.exists(leftover):
                say("ok   no Claude Code inside the program (you install your own)")
            elif sys.prefix != sys.base_prefix:
                say("ok   source checkout: the Claude Code inside the claude-agent-sdk package is not used")
            else:
                raise ValueError(f"{leftover} must not be in the installed program")
        except Exception as exc:
            failed.append("claude")
            say(f"FAIL Claude Code must not be included: {exc.__class__.__name__}: {exc}")
    # Not a failure when it does not work: a machine without a desktop session cannot open windows.
    try:
        import tkinter

        root = tkinter.Tk()
        root.withdraw()
        root.update()
        root.destroy()
        say("Folder dialog: a Tk window can be created here.")
    except Exception as exc:
        say(f"Folder dialog: no Tk window here ({exc.__class__.__name__}); the launcher would ask for a typed path.")
    if failed:
        say(f"Self-check FAILED: {', '.join(failed)}")
        return 1
    say(
        f"Self-check passed: {len(SELFCHECK_MODULES)} modules, voice detection model, Tcl, job object "
        f"(Ahoy {ctx.build.label}, Python {sys.version.split()[0]}, isolated={bool(sys.flags.isolated)})"
    )
    return EXIT_OK


def cmd_gui(args: argparse.Namespace, ctx: Context) -> int:
    from . import gui  # imports this module

    return gui.cmd_gui(args, ctx)


def cmd_pick_folder(args: argparse.Namespace, ctx: Context) -> int:
    """Show the folder dialog and print the choice as JSON (used by the window, see folders.py)."""
    import json

    try:
        answer: dict = {"path": folders.pick_folder(args.title) if args.title else folders.pick_folder()}
    except folders.PickerUnavailable as exc:
        answer = {"unavailable": str(exc) or "no dialog"}
    data = json.dumps(answer).encode("utf-8")
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except (AttributeError, OSError, ValueError):
        return EXIT_ERROR
    return EXIT_OK


# ── command line ──────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ahoy", description="Ahoy for Windows: start, pair, folders, stop.")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="start Ahoy (the default)")
    run.add_argument("--no-ui", action="store_true",
                     help="for automated tests: no dialogs, no key presses, no browser, never waits for Enter")
    run.add_argument("--folder", action="append", metavar="PATH",
                     help="add this folder to the folders the agent may work in (checked like any other)")
    run.add_argument("--confirm-broad", action="store_true",
                     help="with --folder: accept a wide folder such as Documents without asking")
    run.add_argument("--no-browser", action="store_true", help="do not open the pairing page")

    pair = sub.add_parser("pair", help="show the pairing code")
    pair.add_argument("--host", help="address the phone should connect to (default: this computer's LAN address)")
    pair.add_argument("--no-open", action="store_true", help="write the page but do not open it")
    pair.add_argument("--terminal", action="store_true", help="draw the code in this window (shows the secret link)")
    pair.add_argument("--no-pause", action="store_true", help="do not wait for Enter at the end")

    fold = sub.add_parser("folders", help="change the folders the agent may work in")
    fold.add_argument("--no-pause", action="store_true", help=argparse.SUPPRESS)

    stop = sub.add_parser("stop", help="stop a running Ahoy")
    stop.add_argument("--quiet", action="store_true")
    stop.add_argument("--timeout", type=float, default=procs.STOP_REQUEST_TIMEOUT)

    gui = sub.add_parser("gui", help="start Ahoy with its window and tray icon")
    gui.add_argument("--background", action="store_true",
                     help="start with only the tray icon, without opening the window (start at sign-in)")

    pick = sub.add_parser("pick-folder", help=argparse.SUPPRESS)
    pick.add_argument("--title", default="")

    sub.add_parser("status", help="is Ahoy running?")
    sub.add_parser("selfcheck", help="check that the bundle can load everything it needs")
    return parser


COMMANDS = {
    "run": cmd_run, "pair": cmd_pair, "folders": cmd_folders, "stop": cmd_stop,
    "status": cmd_status, "selfcheck": cmd_selfcheck, "gui": cmd_gui, "pick-folder": cmd_pick_folder,
}


def main(argv: list[str] | None = None, *, ctx: Context | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        argv = ["run", *argv]
    args = build_parser().parse_args(argv)
    announce_install_dir()
    _prepare_output()
    _quiet_library_logging()
    command = args.command or "run"
    waits = command in ("run", "pair", "folders")
    interactive = waits and not getattr(args, "no_ui", False) and not getattr(args, "no_pause", False)
    if ctx is None:
        ctx = Context(paths=default_paths(), console=Console(interactive=interactive), build=build_info())
        if command == "run" and (args.no_ui or args.no_browser):
            ctx.open_browser = False
    try:
        return COMMANDS[command](args, ctx)
    except KeyboardInterrupt:
        return EXIT_OK
    except Exception:
        ctx.console.say("")
        ctx.console.say("!! Ahoy hit an unexpected error:")
        for line in traceback.format_exc().splitlines():
            ctx.console.say("   " + line)
        ctx.console.pause()
        return EXIT_ERROR
