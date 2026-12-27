# SPDX-License-Identifier: AGPL-3.0-only
"""What the Ahoy window shows and does, without any window: the state behind the page.

:class:`Controller` owns the services (start, stop, restart, noticing that one died), the list
of allowed folders, the report on Claude Code / Codex, and whether a phone is connected. The page
only ever sees :meth:`Controller.status` (plain data) and calls a handful of methods through
:mod:`ahoy_launcher.uiserver`. Nothing here depends on Windows, so all of it is tested on macOS too.

Rules this file keeps:

- **A folder is added only through the folder dialog** that :meth:`Controller.pick_folder` opens on
  this computer. No method takes a path to add. A wide folder (Documents, Desktop, ...) is held
  back as *pending* and added only by :meth:`Controller.confirm_pending`, which takes no path either
  and checks the folder again. Removing takes a path, but only one that is in the list.
- **Secrets stay here.** The status never contains the connection secret or the console token; log
  excerpts have both blanked out.
- **Sessions** come from the task server this launcher started, and an Allow / Deny goes to it with
  the console token (:mod:`ahoy_launcher.sessions`). Only while the services run.
- **Whether a phone is connected** is read from the gateway's own log (handshake and close lines),
  not asked over a connection: a connection would count as a device and could take a call that was
  meant for the phone.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import agents, app, envfile, folders, procs, remote, sessions
from .paths import Paths

PHASES = ("starting", "running", "restarting", "stopping", "stopped", "failed")
PENDING_SECONDS = 180.0
POLL_SECONDS = 0.3
LOG_LINES = 12
LOG_LOOKBACK = 120          # lines read from the end of a log before the excerpt is chosen
FOLDER_REVIEW_SECONDS = 5.0
FOCUS_SECONDS = 30.0        # how long a clicked notice makes the window open on its session

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PEER = re.compile(r"(?:^|\s)peer=(\S+)")
_PLATFORM = re.compile(r"(?:^|\s)platform=(\S+)")
# The services write their logs for the developer, in Chinese. In the failure card of an English
# window the routine lines (level info or debug) that are written in Chinese are left out; warnings,
# errors and Python's own messages stay. The lines a failed start is likely to end with are written
# in English first by the services themselves (see WINDOWS.md, "Language").
_ROUTINE_LINE = re.compile(r"\[(?:info|debug)\s*\]")
_CHINESE = re.compile(r"[\u3400-\u9fff]")
# The gateway's log lines for a device that authenticated and for a connection that ended
# (voice_gateway.ws_server._handle). A test checks that the gateway still writes these words.
LOG_HANDSHAKE = "WS 握手通过"
LOG_CLOSED = "WS 连接关闭"
PHONE_PLATFORM = "ios"


# ── what the window remembers between runs ────────────


class Prefs:
    """A small JSON file in the settings folder. No secrets: three yes/no facts."""

    # ``notify_approval``: a notice at the tray icon when a session needs approval. On unless switched off.
    DEFAULTS = {"paired_once": False, "close_notice_shown": False, "notify_approval": True}

    def __init__(self, path: Path) -> None:
        self.path = path
        self._values = dict(self.DEFAULTS)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key in self.DEFAULTS:
                    if isinstance(raw.get(key), bool):
                        self._values[key] = raw[key]
        except (OSError, ValueError):
            pass

    def get(self, key: str) -> bool:
        return bool(self._values.get(key, self.DEFAULTS.get(key, False)))

    def set(self, key: str, value: bool) -> None:
        if key not in self.DEFAULTS or self._values.get(key) == value:
            return
        self._values[key] = bool(value)
        with contextlib.suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._values), encoding="utf-8")
            os.replace(tmp, self.path)


# ── is a phone connected? ─────────────────────────────


def log_excerpt(lines: list[str], lang: str, limit: int = LOG_LINES) -> list[str]:
    """The last lines of a service log as the failure card shows them, for a window in ``lang``."""
    if lang != "zh":
        lines = [line for line in lines if not (_ROUTINE_LINE.search(line) and _CHINESE.search(line))]
    return lines[-limit:]


def parse_gateway_line(line: str) -> tuple[str, str, str] | None:
    """``("open" | "close", peer, platform)`` for the two log lines that matter, else None."""
    if LOG_HANDSHAKE in line:
        kind = "open"
    elif LOG_CLOSED in line:
        kind = "close"
    else:
        return None
    plain = _ANSI.sub("", line)
    peer = _PEER.search(plain)
    if not peer:
        return None
    platform = _PLATFORM.search(plain)
    return kind, peer.group(1), (platform.group(1) if platform else "")


class PhoneWatch:
    """Follows the gateway's log and keeps the set of devices that are connected right now."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset: int | None = None
        self._rest = b""
        self._peers: dict[str, str] = {}
        self.seen_phone = False

    def history_has_phone(self) -> bool:
        """Did a phone ever get through, as far as the current log file remembers?"""
        try:
            with open(self.path, "rb") as handle:
                for raw in handle:
                    found = parse_gateway_line(raw.decode("utf-8", "replace"))
                    if found and found[0] == "open" and found[2] == PHONE_PLATFORM:
                        return True
        except OSError:
            pass
        return False

    def follow(self) -> None:
        """Start following at the current end of the log (call just before the gateway starts)."""
        try:
            self._offset = self.path.stat().st_size
        except OSError:
            self._offset = 0
        self._rest = b""
        self._peers = {}

    def stop(self) -> None:
        self._offset = None
        self._rest = b""
        self._peers = {}

    @property
    def following(self) -> bool:
        return self._offset is not None

    def poll(self) -> None:
        if self._offset is None:
            return
        try:
            size = self.path.stat().st_size
            if size < self._offset:  # the service started a fresh file
                self._offset, self._rest = 0, b""
            if size == self._offset:
                return
            with open(self.path, "rb") as handle:
                handle.seek(self._offset)
                data = handle.read(4 * 1024 * 1024)
        except OSError:
            return
        self._offset += len(data)
        lines = (self._rest + data).split(b"\n")
        self._rest = lines.pop()
        for raw in lines:
            found = parse_gateway_line(raw.decode("utf-8", "replace"))
            if not found:
                continue
            kind, peer, platform = found
            if kind == "open":
                self._peers[peer] = platform
                if platform == PHONE_PLATFORM:
                    self.seen_phone = True
            else:
                self._peers.pop(peer, None)

    @property
    def phones(self) -> int:
        return sum(1 for platform in self._peers.values() if platform == PHONE_PLATFORM)


# ── start at sign-in ──────────────────────────────────


class NoAutostart:
    """Where "start at sign-in" does not exist (not Windows)."""

    supported = False

    def enabled(self) -> bool:
        return False

    def set(self, enabled: bool) -> bool:
        return False


@dataclass
class _Pending:
    path: str
    at: float


def _open_folder(path: Path) -> bool:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
            return True
    except OSError:
        pass
    return False


class Controller:
    def __init__(
        self,
        ctx: app.Context,
        *,
        prefs: Prefs | None = None,
        autostart=None,
        on_show: Callable[[], None] | None = None,
        state_extra: dict | None = None,
        open_folder: Callable[[Path], bool] = _open_folder,
        clock: Callable[[], float] = time.monotonic,
        lang: str = "en",
    ) -> None:
        self.ctx = ctx
        self.lang = lang  # the language of the window: for log excerpts and what the task service is asked for
        self.paths: Paths = ctx.paths
        self.prefs = prefs or Prefs(self.paths.ui_prefs)
        self.autostart = autostart or NoAutostart()
        self.on_show = on_show
        self.state_extra = dict(state_extra or {})
        self.open_folder = open_folder
        self.clock = clock
        self.quit_event = threading.Event()
        self.phone = PhoneWatch(self.paths.log_file("ws-gateway"))

        self._lock = threading.RLock()
        self._commands: queue.Queue[tuple[str, str]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._phase = "stopped"
        self._reason = ""  # why it is restarting: "" or "folders"
        self._failures: list[dict] = []
        self._notice: dict | None = None
        self._pending: _Pending | None = None
        self._picking = False
        self._pick_lock = threading.Lock()
        self._agents: list[agents.AgentReport] | None = None
        self._agents_checking = False
        self._network_public = False
        self._review: tuple[tuple[str, ...], float, list[dict]] | None = None
        self._revision = 0
        self.sessions = sessions.Sessions(self._task_api, log=self.log)
        self.notify_supported = False      # set by the window launcher when there is a tray icon to notify at
        self._focus: tuple[str, int, float] | None = None   # session to open in the window, counter, when

    # ── small helpers ─────────────────────────────────

    def log(self, text: str = "") -> None:
        self.ctx.console.say(text)

    def _secrets(self) -> tuple[str, ...]:
        found = [app._token(self.ctx)]
        try:
            found.append((self.paths.data / "console_token").read_text(encoding="utf-8").strip())
        except OSError:
            pass
        return tuple(secret for secret in found if secret)

    def _set_phase(self, phase: str, reason: str = "") -> None:
        with self._lock:
            self._phase = phase
            self._reason = reason
            self._revision += 1

    @property
    def phase(self) -> str:
        return self._phase

    @property
    def revision(self) -> int:
        """Goes up whenever the phase changes (the tray uses it to refresh its text)."""
        return self._revision

    # ── the worker: one thread does all starting and stopping ──

    def start_worker(self) -> None:
        if self._thread is None:
            if self.ctx.job is None:
                self.ctx.job = procs.KillOnCloseJob()
            if self.phone.history_has_phone():
                self.prefs.set("paired_once", True)
            self._thread = threading.Thread(target=self._run, name="ahoy-controller", daemon=True)
            self._thread.start()
            threading.Thread(target=self._check_network, name="ahoy-network", daemon=True).start()

    def request(self, command: str, reason: str = "") -> bool:
        """Ask for ``start``, ``stop``, ``restart`` or ``quit``. Returns at once."""
        with self._lock:
            phase = self._phase
            if command == "start":
                if phase in ("starting", "running", "restarting"):
                    return False
                self._phase, self._reason, self._failures = "starting", "", []
            elif command == "stop":
                if phase in ("stopped", "stopping"):
                    return False
                self._phase, self._reason, self._failures = "stopping", "", []
            elif command == "restart":
                self._phase, self._reason, self._failures = "restarting", reason, []
            elif command == "quit":
                if phase not in ("stopped", "failed"):
                    self._phase, self._reason = "stopping", ""
            else:
                return False
            self._revision += 1
        self._commands.put((command, reason))
        return True

    def shutdown(self, timeout: float = 60.0) -> None:
        """Stop the services and the worker (the launcher is quitting)."""
        self._commands.put(("quit", ""))
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)
        if self.ctx.services:  # the worker never ran, or did not finish in time
            self._stop_services()

    def _run(self) -> None:
        try:
            while True:
                try:
                    command, reason = self._commands.get(timeout=POLL_SECONDS)
                except queue.Empty:
                    command, reason = self._poll_requests(), ""
                if command == "quit":
                    break
                try:
                    if command == "start":
                        if not self.ctx.services:
                            self._start("starting", "")
                    elif command == "stop":
                        self._stop()
                    elif command == "restart":
                        self._stop(phase="restarting", reason=reason)
                        self._start("restarting", reason)
                        self.recheck_agents()
                    self._watch()
                except Exception as exc:  # never let the worker die: the window would freeze
                    self.log(f"!! unexpected error in the controller: {exc.__class__.__name__}")
                    self._stop_services()
                    with self._lock:
                        self._failures = [{"kind": "error", "service": "", "logs": []}]
                    self._set_phase("failed")
        finally:
            try:
                self._stop()
            finally:
                self.quit_event.set()

    def _poll_requests(self) -> str | None:
        if procs.take_request(self.paths.stop_request):
            self.log("Stop requested.")
            return "quit"
        if procs.take_request(self.paths.restart_request):
            self._set_phase("restarting")
            return "restart"
        if procs.take_request(self.paths.show_request) and self.on_show is not None:
            try:
                self.on_show()
            except Exception as exc:
                self.log(f"!! could not show the window: {exc.__class__.__name__}")
        return None

    def _interrupted(self) -> bool:
        """Something else was asked for while the services are still starting."""
        return not self._commands.empty() or self.paths.stop_request.exists()

    # ── start ─────────────────────────────────────────

    def _tails(self, service: str) -> list[dict]:
        hide = self._secrets()
        found = []
        for path in (self.paths.log_file(service), self.paths.start_log_file(service)):
            lines = log_excerpt(procs.tail(path, LOG_LOOKBACK, hide=hide), self.lang)
            if lines:
                found.append({"file": path.name, "lines": lines})
        return found

    def _failure(self, kind: str, service: str, port: int | None, **more) -> dict:
        logs = self._tails(service) if kind != "port" else []
        joined = "\n".join(line for log in logs for line in log["lines"]).lower()
        item = {
            "kind": kind, "service": service, "port": port, "logs": logs,
            "port_hint": any(mark in joined for mark in app._PORT_BUSY_MARKS),
        }
        item.update(more)
        return item

    def _fail(self, failures: list[dict]) -> None:
        for item in failures:
            self.log(f"!! {item['kind']}: {item['service'] or 'launcher'}"
                     + (f" (port {item['port']})" if item.get("port") else ""))
        self._stop_services()
        with self._lock:
            self._failures = failures
        self._set_phase("failed")

    def _start(self, phase: str, reason: str) -> None:
        ctx = self.ctx
        with self._lock:
            self._failures = []
        self._set_phase(phase, reason)
        envfile.ensure_defaults(self.paths.env_file)
        task_port, ws_port, ws_host = app._ports(ctx)
        ports = {"task-server": task_port, "ws-gateway": ws_port}
        busy = []
        if procs.port_open("127.0.0.1", task_port):
            busy.append(self._failure("port", "task-server", task_port))
        if procs.port_open(procs.probe_host(ws_host), ws_port):
            busy.append(self._failure("port", "ws-gateway", ws_port))
        if busy:
            self._fail(busy)
            return

        self.log("Starting the services ...")
        self.phone.follow()
        ctx.services = [
            procs.start_service(self.paths, spec, version=ctx.build.version, build=ctx.build.build, job=ctx.job)
            for spec in procs.SERVICE_SPECS
        ]
        self._write_state(task_port, ws_port)

        deadline = time.monotonic() + ctx.start_timeout
        task_ready = gateway_ready = False
        while time.monotonic() < deadline:
            if self._interrupted():
                # Whoever asked has already set the phase ("stopping", "restarting"); a stop
                # request file means the launcher is about to quit.
                self.log("Start interrupted.")
                self._stop_services()
                return
            dead = [service for service in ctx.services if not service.alive()]
            if dead:
                self._fail([
                    self._failure("exited", service.spec.name, ports.get(service.spec.name), code=service.exit_code)
                    for service in dead
                ])
                return
            if not task_ready:
                task_ready = procs.task_health(task_port) is not None
            if not gateway_ready:
                gateway_ready = procs.port_open(procs.probe_host(ws_host), ws_port)
            if task_ready and gateway_ready:
                break
            ctx.sleep(0.3)
        if not (task_ready and gateway_ready):
            self._fail([
                self._failure("timeout", service.spec.name, ports.get(service.spec.name),
                              seconds=int(ctx.start_timeout))
                for ready, service in zip((task_ready, gateway_ready), list(ctx.services)) if not ready
            ])
            return
        # Only now, and never waited for: a problem with it must not keep Ahoy from starting.
        ctx.remote.start(ctx.job)
        self._write_state(task_port, ws_port)
        self.log(f"Ahoy is running: task service on 127.0.0.1:{task_port}, gateway on port {ws_port}.")
        self._set_phase("running")

    def _write_state(self, task_port: int | None = None, ws_port: int | None = None) -> None:
        extra = dict(self.state_extra)
        if task_port and ws_port:
            extra.update({"task_port": task_port, "ws_port": ws_port})
        with contextlib.suppress(OSError):
            procs.write_state(self.paths, self.ctx.running_services(), extra)

    # ── stop ──────────────────────────────────────────

    def _stop_services(self) -> None:
        ctx = self.ctx
        services = ctx.running_services()
        if services:
            results = procs.stop_services(services, ctx.job, sleep=ctx.sleep)
            for service in services:
                how = results.get(service.spec.name, "gone")
                words = {"clean": "stopped", "forced": "did not stop in time and was ended",
                         "gone": "was not running"}[how]
                self.log(f"  The {service.spec.title} {words}.")
            ctx.services = []
        ctx.remote.stopped()
        self.phone.stop()
        self.sessions.forget()
        self._write_state()

    def _stop(self, phase: str = "stopped", reason: str = "") -> None:
        if self.ctx.services:
            self._set_phase("stopping" if phase == "stopped" else phase, reason)
            self._stop_services()
        with self._lock:
            keep_failure = self._phase == "failed" and phase == "stopped"
        if not keep_failure:
            self._set_phase(phase, reason)

    # ── watching while it runs ────────────────────────

    def _watch(self) -> None:
        if self._phase != "running":
            return
        ports = dict(zip(("task-server", "ws-gateway"), app._ports(self.ctx)[:2]))
        dead = [service for service in self.ctx.services if not service.alive()]
        if dead:
            self._fail([
                self._failure("died", service.spec.name, ports.get(service.spec.name), code=service.exit_code)
                for service in dead
            ])
            return
        if self.ctx.remote.poll(self.ctx.job, self.log):
            self._write_state(*app._ports(self.ctx)[:2])
        self.phone.poll()
        if self.phone.seen_phone:
            self.prefs.set("paired_once", True)

    def _check_network(self) -> None:
        try:
            self._network_public = "public" in (self.ctx.network_category() or "").lower()
        except Exception:
            self._network_public = False

    # ── folders ───────────────────────────────────────

    def _folders(self) -> list[str]:
        return app.current_folders(self.ctx)

    def _reviewed(self) -> list[dict]:
        items = tuple(self._folders())
        now = self.clock()
        cached = self._review
        if cached and cached[0] == items and now - cached[1] < FOLDER_REVIEW_SECONDS:
            return cached[2]
        result = []
        for item, verdict in folders.review(list(items)):
            result.append({"path": item, "ok": verdict.ok, "code": "" if verdict.ok else (verdict.code or "unknown")})
        self._review = (items, now, result)
        return result

    def _store(self, items: list[str]) -> bool:
        try:
            envfile.set_values(self.paths.env_file, {envfile.KEY_ALLOWED_DIRS: folders.join(items)})
        except envfile.EnvValueError:
            return False
        self._review = None
        return True

    def _list_changed(self) -> None:
        """The services read the list when they start: restart them when they are up."""
        if self._phase in ("running", "starting", "restarting"):
            self.request("restart", "folders")

    def _add(self, path: str) -> dict:
        items = self._folders()
        updated = folders.add(items, path)
        if updated == items:
            self._notice = {"kind": "exists", "path": path}
            return {"result": "exists"}
        if not self._store(updated):
            self._notice = {"kind": "refused", "path": path, "code": "not_storable"}
            return {"result": "refused"}
        self.log(f"Folder added: {path}")
        self._notice = None
        self._list_changed()
        return {"result": "added"}

    def pick_folder(self) -> dict:
        """Open the folder dialog on this computer and judge what was chosen. Blocks until it closes.

        Takes no path: the only way a folder gets in is the dialog.
        """
        if not self._pick_lock.acquire(blocking=False):
            return {"result": "busy"}
        try:
            with self._lock:
                self._picking, self._notice, self._pending = True, None, None
            try:
                chosen = self.ctx.picker()
            except folders.PickerUnavailable as exc:
                self.log(f"!! The folder dialog is not available: {exc}")
                self._notice = {"kind": "no_dialog"}
                return {"result": "no_dialog"}
            if not chosen:
                return {"result": "cancelled"}
            verdict = folders.check(chosen)
            with self._lock:
                if not verdict.ok:
                    self.log(f"Folder refused ({verdict.code or 'unknown'}).")
                    self._notice = {"kind": "refused", "path": verdict.path or chosen,
                                    "code": verdict.code or "unknown"}
                    return {"result": "refused"}
                if verdict.broad:
                    self._pending = _Pending(verdict.path, self.clock())
                    self._notice = {"kind": "broad", "path": verdict.path}
                    return {"result": "broad"}
                return self._add(verdict.path)
        finally:
            self._picking = False
            self._pick_lock.release()

    def confirm_pending(self) -> dict:
        """Add the wide folder that the dialog returned a moment ago. Takes no path."""
        with self._lock:
            pending, self._pending = self._pending, None
            if pending is None:
                return {"result": "nothing"}
            if self.clock() - pending.at > PENDING_SECONDS:
                self._notice = {"kind": "expired"}
                return {"result": "expired"}
            verdict = folders.check(pending.path)  # it may have changed in the meantime
            if not verdict.ok:
                self._notice = {"kind": "refused", "path": pending.path, "code": verdict.code or "unknown"}
                return {"result": "refused"}
            return self._add(verdict.path)

    def cancel_pending(self) -> dict:
        with self._lock:
            self._pending = None
            self._notice = None
        return {"result": "ok"}

    def dismiss_notice(self) -> dict:
        with self._lock:
            if self._notice and self._notice.get("kind") != "broad":
                self._notice = None
        return {"result": "ok"}

    def remove_folder(self, path: str) -> dict:
        with self._lock:
            items = self._folders()
            if not isinstance(path, str) or path not in items:
                return {"result": "unknown"}
            if not self._store([item for item in items if item != path]):
                return {"result": "failed"}
            self.log(f"Folder removed: {path}")
            self._notice = None
            self._list_changed()
            return {"result": "removed"}

    # ── Claude Code / Codex ───────────────────────────

    def recheck_agents(self) -> bool:
        with self._lock:
            if self._agents_checking:
                return False
            self._agents_checking = True
        threading.Thread(target=self._detect, name="ahoy-agents", daemon=True).start()
        return True

    def _detect(self) -> None:
        try:
            values = self.ctx.settings()
            reports = self.ctx.detect(
                envfile.effective(values, "CLAUDE_BIN") or None, envfile.effective(values, "CODEX_BIN") or None
            )
            for report in reports:
                self.log(f"{report.title}: {report.state}")
        except Exception as exc:
            self.log(f"!! could not look for Claude Code / Codex: {exc.__class__.__name__}")
            reports = [agents.AgentReport(name, agents.UNKNOWN) for name in agents.TITLES]
        with self._lock:
            self._agents = list(reports)
            self._agents_checking = False

    @staticmethod
    def _agent_row(report: agents.AgentReport) -> dict:
        installed = bool(report.path)
        return {
            "name": report.name,
            "title": report.title,
            "state": report.state,
            "installed": installed,
            "version": report.version,
            "bad_path": bool(report.problem) and report.state == agents.MISSING,
            "key": "CLAUDE_BIN" if report.name == "claude" else "CODEX_BIN",
            # A batch file that was found but cannot be used: the remedy is to update that install
            # (the npm command, last in the list), not to install a second copy.
            "install": (report.install[-1] if report.unusable else report.install[0]) if report.install else "",
            "login": report.login_command,
            "unusable": report.unusable[0] if report.unusable else "",
            # Codex too old for the newest models: which model, which version it needs, how to update.
            "outdated": (
                {"model": report.outdated[0], "needs": report.outdated[1],
                 "update": agents.UPDATE_COMMANDS.get(report.name, "")}
                if report.outdated else None
            ),
        }

    # ── pairing code ──────────────────────────────────

    def pairing(self) -> dict:
        """The pairing code as a grid of dark and light squares. The link itself never leaves here."""
        from voice_gateway import pair, qr

        if self._phase != "running":
            return {"ok": False, "error": "stopped"}
        task_port, ws_port, ws_host = app._ports(self.ctx)
        token = app._token(self.ctx)
        found = self.ctx.remote.wait_for_id(3.0)
        try:
            link = pair.build_link(token=token, port=ws_port, bind_host=ws_host,
                                   iroh=found.endpoint_id if found else None,
                                   relay=found.relay_url if found else None)
        except pair.PairingError:
            try:
                pair.build_link(token=token, port=ws_port, bind_host=ws_host, candidates=["192.168.1.1"])
            except pair.PairingError:
                self.log("!! Cannot make a pairing code from the current settings (secret, WS_HOST or WS_PORT).")
                return {"ok": False, "error": "settings"}
            self.log("!! Cannot make a pairing code: no private LAN address on this computer.")
            return {"ok": False, "error": "address"}
        code = qr.encode(link.url, level="M")
        self.log(f"Pairing code shown for {link.host}:{link.port} (token not logged).")
        return {
            "ok": True,
            "host": link.host,
            "port": link.port,
            "size": code.size,
            "rows": ["".join("1" if cell else "0" for cell in row) for row in code.modules],
            "remote": link.iroh is not None,  # works away from home too
            "network_public": self._network_public,
        }

    # ── sessions (see ahoy_launcher.sessions) ─────────

    def _task_api(self) -> sessions.TaskApi:
        return sessions.TaskApi(app._ports(self.ctx)[0], self.paths.data / "console_token", lang=self.lang)

    def session_list(self) -> dict:
        """The sessions of the task server that this launcher started. Nothing while it is not running."""
        if self._phase != "running":
            return {"ok": False, "reason": "stopped"}
        return self.sessions.list()

    def session_detail(self, session_id: str, after: int) -> dict:
        if self._phase != "running":
            return {"ok": False, "reason": "stopped"}
        return self.sessions.detail(session_id, after)

    def session_decide(self, session_id: str, request_id: str, decision: str) -> dict:
        """Allow / Deny clicked in the window, for exactly the request that was on screen."""
        if self._phase != "running":
            return {"result": "stopped"}
        return self.sessions.decide(session_id, request_id, decision)

    def session_stop(self, session_id: str) -> dict:
        """Stop clicked (and confirmed) in the window, for the session that was on screen."""
        if self._phase != "running":
            return {"result": "failed"}
        return self.sessions.stop(session_id)

    # ── notices at the tray icon (see ahoy_launcher.notify) ──

    def set_notify(self, enabled: bool) -> dict:
        self.prefs.set("notify_approval", bool(enabled))
        self.log(f"Notices for sessions that need approval: {'on' if enabled else 'off'}")
        return {"result": "ok", "enabled": self.prefs.get("notify_approval")}

    def waiting_requests(self) -> list[dict] | None:
        return self.sessions.waiting_requests() if self._phase == "running" else None

    def focus_session(self, session_id: str) -> None:
        """A notice was clicked: the window should open on this session (for the next half minute)."""
        if isinstance(session_id, str) and sessions.ID.match(session_id):
            with self._lock:
                self._focus = (session_id, (self._focus[1] if self._focus else 0) + 1, self.clock())

    # ── the rest ──────────────────────────────────────

    def set_autostart(self, enabled: bool) -> dict:
        ok = bool(self.autostart.supported) and self.autostart.set(bool(enabled))
        self.log(f"Start at sign-in: {'on' if self.autostart.enabled() else 'off'}")
        return {"result": "ok" if ok else "failed", "enabled": self.autostart.enabled()}

    def open_logs(self) -> dict:
        return {"result": "ok" if self.open_folder(self.paths.logs) else "failed"}

    def status(self) -> dict:
        """Everything the page shows. Plain data, no secrets."""
        with self._lock:
            phase, reason = self._phase, self._reason
            failures = list(self._failures)
            notice = dict(self._notice) if self._notice else None
            if notice and notice.get("kind") == "broad" and (
                self._pending is None or self.clock() - self._pending.at > PENDING_SECONDS
            ):
                self._pending, self._notice, notice = None, {"kind": "expired"}, {"kind": "expired"}
            reports = list(self._agents) if self._agents is not None else None
            checking = self._agents_checking
            focus = self._focus if self._focus and self.clock() - self._focus[2] < FOCUS_SECONDS else None
        task_port, ws_port, _ = app._ports(self.ctx)
        listed = self._reviewed()
        ready = [report for report in (reports or []) if report.usable and report.path]
        signed_in = [report for report in ready if report.state == agents.CONNECTED]
        running = phase == "running"
        build = self.ctx.build
        return {
            "phase": phase,
            "reason": reason,
            "failures": failures,
            "ports": {"task": task_port, "gateway": ws_port},
            "folders": listed,
            "picking": self._picking,
            "notice": notice,
            "agents": [self._agent_row(report) for report in reports] if reports is not None else None,
            "agents_checking": checking or reports is None,
            "phone": {
                "known": running and self.phone.following,
                "connected": self.phone.phones if running else 0,
                "paired": self.prefs.get("paired_once"),
            },
            "remote": self.ctx.remote.state() if running else remote.OFF,
            "checklist": {
                "folder": bool(listed),
                "agent": bool(ready),
                "agent_title": (signed_in or ready)[0].title if ready else "",
                "agent_signed_in": bool(signed_in),
                "paired": self.prefs.get("paired_once"),
            },
            "autostart": {"supported": bool(self.autostart.supported), "enabled": self.autostart.enabled()},
            "notify": {"supported": bool(self.notify_supported), "enabled": self.prefs.get("notify_approval")},
            # A clicked notice: the page opens this session once (it remembers the counter).
            "focus": {"session": focus[0], "seq": focus[1]} if focus else None,
            "network_public": self._network_public,
            "build": {"version": build.version, "build": build.build, "commit": build.commit},
        }
