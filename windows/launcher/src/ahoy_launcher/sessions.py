# SPDX-License-Identifier: AGPL-3.0-only
"""Sessions in the Ahoy window: the list, one conversation, and Allow / Deny on this computer.

The launcher asks the task server on ``127.0.0.1`` and hands the page plain, already shortened data.
The page never talks to the task server, and nothing here is passed on as it came: every text goes
through :func:`clean`, every structure is rebuilt field by field.

Where the data comes from (all of it exists for the phone already, see ``task_server.api``):

- ``GET /sessions``, ``GET /tasks``, ``GET /permissions``: the list and its states.
- ``GET /sessions/{id}/transcript?after=N``: the conversation, in steps.
- ``POST /console/permissions/{request_id}``: Allow / Deny. This one needs the *console token*
  (``data/console_token``, readable by this account only): the task server accepts it from this
  computer only, without the marks of a browser or a proxy. The gateway never reads that file, so
  nothing the phone or the network sends can arrive through this door. The token is read for each
  request and is never logged, returned or stored.
- ``POST /console/sessions/{session_id}/cancel``: Stop. The same door and the same token. It stops
  what the session is doing and what it has queued, the way "hold to interrupt" does on the phone.

Rules this file keeps, each with a test (``tests/test_sessions.py``):

- **Conversation text is not trusted.** Agent output, file names, tool arguments and speech
  transcripts are written by a model that reads untrusted files and web pages. Control characters
  and the characters that reorder text on screen (right-to-left overrides and their relatives) are
  replaced by a visible ``<U+202E>``, so that a command can never be displayed as something else
  than it is. The page then shows everything with ``textContent``.
- **Allow / Deny answers one request**: the one whose id the page sends, which must be one that
  this launcher showed for that session, in full. It is looked up again just before answering; if
  it is no longer waiting (answered on the phone, timed out, replaced by a newer one) the answer is
  ``stale`` and nothing is approved. The task server checks the same thing once more.
- **A request that could not be shown in full cannot be allowed here**, only denied.
- **Stop names one session**, and only one the task server listed to this launcher. A session that
  has nothing to stop any more (finished, or stopped on the phone) answers ``stale``.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

CONSOLE_TOKEN_HEADER = "X-Console-Token"
# The task service answers in English when asked with this header (names of AI providers, error
# texts); without it, in Chinese. The same header the gateway sends for an English phone.
LANG_HEADER = "X-Speech-Lang"
ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DECISIONS = ("allow", "deny")

SUMMARY_CHARS = 160         # one line of tool activity
TITLE_CHARS = 200
TEXT_CHARS = 20_000         # one user or agent message
DETAIL_CHARS = 4_000        # a tool result, opened
REQUEST_CHARS = 200_000     # an approval request: beyond this it is not shown, and cannot be allowed
FIRST_LINES = 300           # lines sent when a conversation is opened
MAX_RESPONSE = 32 * 1024 * 1024
LIST_SECONDS = 1.0          # the list is asked for at most this often
SHOWN_KEPT = 200            # request ids remembered as "shown in this window"

# Tool input fields, most telling first (the same order as the iPhone / Mac app's one-line summary).
SUMMARY_KEYS = ("command", "file_path", "pattern", "url", "path", "prompt", "query")
IMAGE_TOOL = "mcp__speech2agent__send_image_to_user"

STATES = ("waiting", "running", "failed", "unread", "idle")


# ── untrusted text ────────────────────────────────────


def _is_hidden(code: int) -> bool:
    """A character that draws nothing itself but can change what the user sees."""
    if code in (0x09, 0x0A):
        return False
    return (
        code < 0x20 or 0x7F <= code <= 0x9F          # control characters
        or code in (0x061C, 0x200E, 0x200F)           # direction marks
        or 0x202A <= code <= 0x202E                   # embeddings and overrides
        or 0x2066 <= code <= 0x2069                   # isolates
        or code in (0x200B, 0x2060, 0xFEFF)           # zero-width space, word joiner, BOM
        or 0xD800 <= code <= 0xDFFF                   # half a surrogate pair
        or 0xE0000 <= code <= 0xE007F                 # invisible "tag" characters
    )


def clean(value: object, limit: int | None = None) -> str:
    """``value`` as text that shows what it contains. Never raises."""
    if not isinstance(value, str):
        return ""
    text = value.replace("\r\n", "\n").replace("\r", "\n").replace(" ", "\n").replace(" ", "\n")
    if any(_is_hidden(ord(char)) for char in text):
        text = "".join(f"<U+{ord(char):04X}>" if _is_hidden(ord(char)) else char for char in text)
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + "…"
    return text


def one_line(value: object, limit: int = SUMMARY_CHARS) -> str:
    return clean(" ".join(value.split()) if isinstance(value, str) else "", limit)


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


# ── the list ──────────────────────────────────────────


def _epoch(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        return None
    if found.tzinfo is None:
        found = found.replace(tzinfo=timezone.utc)
    return found.timestamp()


def session_state(view: dict, last_task_status: str | None = None) -> str:
    """One of :data:`STATES`, from what the task server says about a session.

    The task server knows three states (idle, running, waiting) and two counters (requests waiting
    for an answer, reports not looked at yet). "failed" is the last task of an idle session having
    failed.
    """
    status = view.get("status")
    if status == "waiting" or _number(view.get("pending_permissions")) > 0:
        return "waiting"
    if status == "running":
        return "running"
    if last_task_status == "failed":
        return "failed"
    if _number(view.get("unread_reports")) > 0:
        return "unread"
    return "idle"


def session_row(view: object, last_task_status: str | None = None, now: float | None = None) -> dict | None:
    """What the page gets for one session, or None for something that is not a session."""
    if not isinstance(view, dict) or not isinstance(view.get("id"), str) or not ID.match(view["id"]):
        return None
    now = time.time() if now is None else now
    active = _epoch(view.get("last_active_at"))
    agent = " · ".join(part for part in (one_line(view.get("provider_name"), 40), one_line(view.get("model_label"), 60))
                       if part)
    state = session_state(view, last_task_status)
    return {
        "id": view["id"],
        "title": one_line(view.get("title"), TITLE_CHARS),
        "folder": one_line(view.get("workdir"), 400),
        "state": state,
        "waiting": max(_number(view.get("pending_permissions")), 1 if state == "waiting" else 0),
        "unread": _number(view.get("unread_reports")),
        "age": max(0, int(now - active)) if active is not None else None,
        "agent": agent,
    }


def sort_rows(rows: list[dict]) -> list[dict]:
    """Sessions that wait for the user first, then the most recently active."""
    return sorted(rows, key=lambda row: (row["state"] != "waiting", row["age"] if row["age"] is not None else 1 << 62,
                                         row["id"]))


def last_task_statuses(tasks: object) -> dict[str, str]:
    """session id -> status of its newest task (``GET /tasks`` is newest first)."""
    found: dict[str, str] = {}
    for task in tasks if isinstance(tasks, list) else []:
        if isinstance(task, dict) and isinstance(task.get("session_id"), str) and isinstance(task.get("status"), str):
            found.setdefault(task["session_id"], task["status"])
    return found


# ── one conversation ──────────────────────────────────


def tool_summary(tool_input: object) -> str:
    """The most telling argument of a tool call, on one line (never the whole input)."""
    if not isinstance(tool_input, dict):
        return ""
    for key in SUMMARY_KEYS:
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return one_line(value)
    if not tool_input:
        return ""
    return one_line(", ".join(str(key) for key in tool_input))


def line_for(event: object) -> dict | None:
    """One transcript event as one line for the page, or None when it is not shown.

    The same choices as the iPhone / Mac app (``TerminalLine.swift``): a tool call is one line with
    its most telling argument, a tool result is one line that can be opened, the stub of a
    permission request is skipped (the live request is shown with its buttons).
    """
    if not isinstance(event, dict) or not isinstance(event.get("seq"), int):
        return None
    payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
    kind, seq = event.get("kind"), event["seq"]
    use = payload.get("tool_use_id")
    use = use if isinstance(use, str) and len(use) <= 128 else ""

    def images() -> int:
        found = payload.get("images")
        return len(found) if isinstance(found, list) else 0

    if kind == "user_instruction":
        return {"seq": seq, "kind": "user", "text": clean(payload.get("text"), TEXT_CHARS).strip(), "images": images()}
    if kind == "assistant_text":
        text = clean(payload.get("text"), TEXT_CHARS).strip()
        return {"seq": seq, "kind": "agent", "text": text} if text else None
    if kind == "tool_use":
        name = payload.get("name") if isinstance(payload.get("name"), str) else "?"
        return {"seq": seq, "kind": "tool", "image_tool": name == IMAGE_TOOL,
                "name": "" if name == IMAGE_TOOL else one_line(name, 80),
                "text": tool_summary(payload.get("input")), "use": clean(use)}
    if kind == "tool_result":
        full = payload.get("content") if isinstance(payload.get("content"), str) else ""
        short = one_line(full)
        detail = clean(full, DETAIL_CHARS).strip()
        return {"seq": seq, "kind": "result", "text": short, "detail": detail if detail != short else "",
                "error": payload.get("is_error") is True, "use": clean(use)}
    if kind == "permission_decision":
        return {"seq": seq, "kind": "decision", "allow": payload.get("allow") is True}
    if kind == "result":
        ms = payload.get("duration_ms")
        cost = payload.get("cost_usd")
        return {"seq": seq, "kind": "turn",
                "seconds": int(ms / 1000) if isinstance(ms, (int, float)) and not isinstance(ms, bool) and ms >= 0 else 0,
                "cost": f"{cost:.2f}" if isinstance(cost, (int, float)) and not isinstance(cost, bool) and 0 <= cost < 1e6
                else ""}
    if kind == "error":
        return {"seq": seq, "kind": "error", "text": clean(payload.get("message"), TEXT_CHARS).strip()}
    if kind == "file_diff":
        return {"seq": seq, "kind": "diff", "text": one_line(payload.get("path"), 400),
                "added": _number(payload.get("added")), "removed": _number(payload.get("removed")), "use": clean(use)}
    if kind == "change_summary":
        files = payload.get("files")
        count = len(files) if isinstance(files, list) else 0
        if not count:
            return None
        return {"seq": seq, "kind": "changes", "files": count,
                "added": _number(payload.get("added")), "removed": _number(payload.get("removed"))}
    if kind == "agent_image":
        count = images()
        return {"seq": seq, "kind": "images", "images": count, "text": one_line(payload.get("caption"), 400)} if count else None
    return None


def lines_for(events: object) -> tuple[list[dict], int]:
    """``(lines, highest seq seen)`` for a list of transcript events."""
    lines, top = [], 0
    for event in events if isinstance(events, list) else []:
        if isinstance(event, dict) and isinstance(event.get("seq"), int):
            top = max(top, event["seq"])
        line = line_for(event)
        if line is not None:
            lines.append(line)
    return lines, top


# ── a request that waits for Allow / Deny ─────────────


def _field_text(value: object) -> str:
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return str(value)


def request_view(request: object) -> dict | None:
    """What the page shows for one waiting request: the action in full, never shortened.

    ``complete`` is False when it is too long to show; the launcher then refuses to allow it.
    """
    if not isinstance(request, dict):
        return None
    request_id = request.get("request_id")
    if not isinstance(request_id, str) or not ID.match(request_id):
        return None
    kind = request.get("kind") if request.get("kind") in ("confirm", "plan", "choice") else "confirm"
    tool_input = request.get("input") if isinstance(request.get("input"), dict) else {}
    fields = []
    for key in (*[key for key in SUMMARY_KEYS if key in tool_input],
                *[key for key in tool_input if key not in SUMMARY_KEYS]):
        fields.append({"name": clean(str(key), 80), "value": clean(_field_text(tool_input[key]))})
    view = {
        "id": request_id,
        "kind": kind,
        "tool": one_line(request.get("tool"), 80),
        "description": clean(request.get("description")).strip(),
        "fields": fields if kind == "confirm" else [],
        "plan": clean(request.get("plan_text")).strip() if kind == "plan" else "",
        "question": clean(request.get("question")).strip() if kind == "choice" else "",
        "options": [clean(option) for option in request.get("options") or [] if isinstance(option, str)]
        if kind == "choice" else [],
    }
    size = (len(view["description"]) + len(view["plan"]) + len(view["question"])
            + sum(len(field["name"]) + len(field["value"]) for field in view["fields"])
            + sum(len(option) for option in view["options"]))
    view["complete"] = size <= REQUEST_CHARS
    if not view["complete"]:
        view.update(fields=[], plan="", options=[], description=view["description"][:2000], question=view["question"][:2000])
    # Allow / Deny is for one action or one plan. A question with options is answered on the phone.
    view["answerable"] = kind in ("confirm", "plan")
    return view


# ── talking to the task server ────────────────────────


class Unreachable(Exception):
    """The task server did not answer."""


class Refused(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the console token goes to the task server only
        return None


class TaskApi:
    """Requests to the task server on this computer. No proxy, no redirects, nothing logged."""

    def __init__(self, port: int, token_file: Path, timeout: float = 5.0, lang: str = "en") -> None:
        self.base = f"http://127.0.0.1:{int(port)}"
        self.token_file = token_file
        self.timeout = timeout
        self._headers = {LANG_HEADER: "en"} if lang == "en" else {}
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _send(self, request: urllib.request.Request) -> object:
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE + 1)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise Refused(exc.code) from None
        except (OSError, urllib.error.URLError, ValueError):
            raise Unreachable() from None
        if len(raw) > MAX_RESPONSE:
            raise Unreachable()
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            raise Unreachable() from None

    def get(self, path: str) -> object:
        return self._send(urllib.request.Request(self.base + path, method="GET", headers=dict(self._headers)))

    def decide(self, request_id: str, decision: str) -> None:
        """Answer one request as the person at this computer. Raises :class:`Refused` (409 = no longer waiting)."""
        if not ID.match(request_id) or decision not in DECISIONS:
            raise Refused(400)
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if len(token) < 32:
            raise Refused(403)
        self._send(urllib.request.Request(
            f"{self.base}/console/permissions/{request_id}",
            data=json.dumps({"decision": decision}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", CONSOLE_TOKEN_HEADER: token, **self._headers},
        ))

    def _token(self) -> str:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if len(token) < 32:
            raise Refused(403)
        return token

    def stop(self, session_id: str) -> int:
        """Stop what one session is doing, as the person at this computer. Returns how many tasks were stopped."""
        if not ID.match(session_id):
            raise Refused(400)
        answer = self._send(urllib.request.Request(
            f"{self.base}/console/sessions/{session_id}/cancel",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json", CONSOLE_TOKEN_HEADER: self._token(), **self._headers},
        ))
        return _number(answer.get("stopped")) if isinstance(answer, dict) else 0


# ── what the controller calls ─────────────────────────


class Sessions:
    """The three things the page can ask for. ``api`` returns a :class:`TaskApi` for the running task server."""

    def __init__(self, api: Callable[[], TaskApi], *, log: Callable[[str], None] = lambda text: None,
                 clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self._api = api
        self._log = log
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._listed: tuple[float, dict] | None = None
        self._known: set[str] = set()            # session ids the task server listed
        self._shown: dict[str, tuple[str, bool]] = {}  # request id -> (session id, may be allowed here)

    def forget(self) -> None:
        """The services stopped: nothing that was shown can be answered any more."""
        with self._lock:
            self._listed, self._known, self._shown = None, set(), {}

    def _requests(self, api: TaskApi) -> list[dict]:
        found = api.get("/permissions")
        requests = found.get("requests") if isinstance(found, dict) else None
        return [item for item in requests if isinstance(item, dict)] if isinstance(requests, list) else []

    def list(self) -> dict:
        with self._lock:
            cached = self._listed
            if cached and self._clock() - cached[0] < LIST_SECONDS:
                return cached[1]
        api = self._api()
        try:
            views = api.get("/sessions")
            try:
                last = last_task_statuses(api.get("/tasks"))
            except (Unreachable, Refused):
                last = {}
        except (Unreachable, Refused):
            return {"ok": False, "reason": "unreachable"}
        now = self._wall()
        rows = [row for row in (session_row(view, last.get(view.get("id")) if isinstance(view, dict) else None, now)
                                for view in (views if isinstance(views, list) else [])) if row]
        rows = sort_rows(rows)
        result = {"ok": True, "sessions": rows, "waiting": sum(1 for row in rows if row["state"] == "waiting")}
        with self._lock:
            self._known = {row["id"] for row in rows}
            self._listed = (self._clock(), result)
        return result

    def detail(self, session_id: str, after: int) -> dict:
        """One conversation: the session, new lines after ``after``, and its waiting requests."""
        if not isinstance(session_id, str) or not ID.match(session_id) or not isinstance(after, int) or after < 0:
            return {"ok": False, "reason": "unknown"}
        with self._lock:
            known = session_id in self._known
        if not known:
            self.list()
            with self._lock:
                if session_id not in self._known:
                    return {"ok": False, "reason": "unknown"}
        api = self._api()
        try:
            view = api.get(f"/sessions/{session_id}")
            transcript = api.get(f"/sessions/{session_id}/transcript?after={after}")
            requests = self._requests(api)
            try:
                last = last_task_statuses(api.get("/tasks"))
            except (Unreachable, Refused):
                last = {}
        except Refused as exc:
            return {"ok": False, "reason": "unknown" if exc.status == 404 else "unreachable"}
        except Unreachable:
            return {"ok": False, "reason": "unreachable"}
        row = session_row(view, last.get(session_id), self._wall())
        if row is None:
            return {"ok": False, "reason": "unknown"}
        lines, top = lines_for(transcript.get("events") if isinstance(transcript, dict) else None)
        earlier = False
        if after == 0 and len(lines) > FIRST_LINES:
            lines, earlier = lines[-FIRST_LINES:], True
        views = [found for found in (request_view(item) for item in requests if item.get("session_id") == session_id)
                 if found]
        with self._lock:
            for found in views:
                self._shown.pop(found["id"], None)
                self._shown[found["id"]] = (session_id, found["complete"] and found["answerable"])
            while len(self._shown) > SHOWN_KEPT:
                self._shown.pop(next(iter(self._shown)))
        return {"ok": True, "session": row, "lines": lines, "next": max(after, top), "earlier": earlier,
                "requests": views}

    def decide(self, session_id: str, request_id: str, decision: str) -> dict:
        """Allow or deny the request the user is looking at. ``stale`` = it is no longer the one waiting."""
        if (not isinstance(session_id, str) or not isinstance(request_id, str) or not ID.match(session_id)
                or not ID.match(request_id) or decision not in DECISIONS):
            return {"result": "refused"}
        with self._lock:
            shown = self._shown.get(request_id)
        if shown is None or shown[0] != session_id:
            return {"result": "refused"}       # this launcher never showed it for that session
        if decision == "allow" and not shown[1]:
            return {"result": "refused"}       # not shown in full, or not a yes/no request
        api = self._api()
        try:
            waiting = self._requests(api)
        except (Unreachable, Refused):
            return {"result": "failed"}
        if not any(item.get("request_id") == request_id and item.get("session_id") == session_id for item in waiting):
            self._drop(request_id)
            return {"result": "stale"}
        try:
            api.decide(request_id, decision)
        except Refused as exc:
            if exc.status == 409:
                self._drop(request_id)
                return {"result": "stale"}
            self._log(f"!! the task service refused the answer from this computer (HTTP {exc.status})")
            return {"result": "failed"}
        except Unreachable:
            return {"result": "failed"}
        self._drop(request_id)
        self._log(f"Request {'allowed' if decision == 'allow' else 'denied'} on this computer.")
        return {"result": "allowed" if decision == "allow" else "denied"}

    def waiting_requests(self) -> list[dict] | None:
        """The requests that wait right now, for the tray notice: ids, kind and tool name, nothing else.

        None when the task service could not be asked. No argument of a request leaves here.
        """
        try:
            found = self._requests(self._api())
        except (Unreachable, Refused):
            return None
        waiting = []
        for item in found:
            request_id, session_id = item.get("request_id"), item.get("session_id")
            if (isinstance(request_id, str) and ID.match(request_id)
                    and isinstance(session_id, str) and ID.match(session_id)):
                kind = item.get("kind") if item.get("kind") in ("confirm", "plan", "choice") else "confirm"
                waiting.append({"id": request_id, "session": session_id, "kind": kind,
                                "tool": one_line(item.get("tool"), 40)})
        return waiting

    def title_of(self, session_id: str) -> str:
        """The title of one session, cleaned and short ("" when it cannot be read)."""
        if not isinstance(session_id, str) or not ID.match(session_id):
            return ""
        try:
            view = self._api().get(f"/sessions/{session_id}")
        except (Unreachable, Refused):
            return ""
        return one_line(view.get("title"), 60) if isinstance(view, dict) else ""

    def stop(self, session_id: str) -> dict:
        """Stop the session the user is looking at. ``stale`` = there was nothing left to stop."""
        if not isinstance(session_id, str) or not ID.match(session_id):
            return {"result": "refused"}
        with self._lock:
            known = session_id in self._known
        if not known:
            return {"result": "refused"}       # not a session the task server listed to this launcher
        try:
            stopped = self._api().stop(session_id)
        except Refused as exc:
            if exc.status == 404:
                return {"result": "stale"}     # the session is gone
            self._log(f"!! the task service refused the stop from this computer (HTTP {exc.status})")
            return {"result": "failed"}
        except Unreachable:
            return {"result": "failed"}
        with self._lock:
            self._listed = None
            for request_id in [key for key, shown in self._shown.items() if shown[0] == session_id]:
                self._shown.pop(request_id, None)
        if not stopped:
            return {"result": "stale"}
        self._log("Session stopped on this computer.")
        return {"result": "stopped"}

    def _drop(self, request_id: str) -> None:
        with self._lock:
            self._shown.pop(request_id, None)
            self._listed = None
