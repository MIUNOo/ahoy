# SPDX-License-Identifier: AGPL-3.0-only
"""The Ahoy window's page and its actions, served to the window on this computer only.

The window is a browser window without browser controls (see :mod:`ahoy_launcher.window`) that loads
one page from this server. A local web server on a computer that runs coding agents is something a
malicious web page would love to talk to, so the rules are strict and each has a test
(``tests/test_uiserver.py``):

- **Loopback only**: bound to ``127.0.0.1`` on a port the system picks at launch, never reused by
  another program while it is open.
- **A secret on every request.** The page is handed out once per *ticket*: a random one-time value
  in the address the launcher itself gives to the window (``/?t=...``), valid for two minutes and
  for one request. The page carries the *key* for this launch, and every call to ``/api/`` must send
  it in the ``X-Ahoy-Key`` header. A web page in the user's ordinary browser knows neither, and a
  browser never adds that header by itself (it is not a cookie). Comparison takes constant time.
- **Host** must be exactly ``127.0.0.1:<port>`` (a DNS-rebinding page arrives with its own name).
- **Origin**, when present, must be this server; every request that changes something must have it.
  ``Sec-Fetch-Site`` must not say the request comes from another site. No CORS headers, ever.
- **Bodies are JSON objects with exactly the expected fields.** The actions that add a folder accept
  no field at all: the folder comes from the dialog the launcher opens, never from the page.
- **Nothing from the network**: one HTML document with its style and script inline, under a content
  policy that forbids everything else.
- **Sessions are text.** The list, a conversation and its waiting request come from
  :mod:`ahoy_launcher.sessions` as plain data and are shown with ``textContent``. Allow / Deny names
  the session and the request; the launcher answers that request or nothing. Stop names the session.
- **No secrets of the services** in the page, in addresses or in logs (requests are not logged at
  all). The pairing code is sent as a grid of squares when the page asks for it and is not stored.

A request that fails any check gets a bare ``403``. Only a reloaded window (right Host, no foreign
Origin, but a used-up ticket) gets a ``403`` that says in words how to open Ahoy again.
"""

from __future__ import annotations

import base64
import hmac
import html
import json
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from urllib.parse import parse_qs, urlsplit

from . import strings

HOST = "127.0.0.1"
KEY_HEADER = "X-Ahoy-Key"
# The page sends this with its status request while its window is visible and has the keyboard:
# the launcher then needs no tray notice for what the user can see.
FRONT_HEADER = "X-Ahoy-Front"
FRONT_SECONDS = 4.0
TICKET_SECONDS = 120.0
MAX_BODY = 16 * 1024

# What each action accepts in its body: field name -> type. Empty = no field at all.
ACTIONS: dict[str, dict[str, type]] = {
    "/api/start": {},
    "/api/stop": {},
    "/api/quit": {},
    "/api/folders/pick": {},
    "/api/folders/confirm": {},
    "/api/folders/cancel": {},
    "/api/folders/remove": {"path": str},
    "/api/notice/dismiss": {},
    "/api/agents/recheck": {},
    "/api/pairing": {},
    "/api/autostart": {"enabled": bool},
    "/api/notify": {"enabled": bool},
    "/api/logs/open": {},
    "/api/bye": {},
    # Allow / Deny for the request on screen: the session it belongs to, its id, the answer.
    "/api/sessions/decide": {"session": str, "request": str, "decision": str},
    # Stop for the session on screen.
    "/api/sessions/stop": {"session": str},
}
_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_AFTER = re.compile(r"^(0|[1-9][0-9]{0,11})$")


def _asset(name: str) -> str:
    return resources.files("ahoy_launcher").joinpath("ui", name).read_text(encoding="utf-8")


def _json_for_html(value: object) -> str:
    """JSON that is safe inside a ``<script>`` element."""
    return (json.dumps(value, ensure_ascii=False)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def render_page(*, key: str, lang: str, nonce: str, icon: bytes | None = None, preview: dict | None = None) -> str:
    icon_uri = "data:image/x-icon;base64," + base64.b64encode(icon).decode("ascii") if icon else ""
    boot = {"key": key, "lang": lang, "strings": strings.table(lang), "icon": icon_uri, "preview": preview}
    page = _asset("page.html")
    for mark, value in (
        ("__LANG__", "zh-Hans" if lang == "zh" else "en"),
        ("__NONCE__", nonce),
        ("__ICON__", f'<link rel="icon" href="{icon_uri}">\n' if icon_uri else ""),
        ("__CSS__", _asset("app.css")),
        ("__JS__", _asset("app.js")),
        ("__BOOT__", _json_for_html(boot)),
    ):
        page = page.replace(mark, value)
    return page


def content_policy(nonce: str) -> str:
    return (
        "default-src 'none'; "
        f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
        "img-src data:; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # Not SO_REUSEADDR: on Windows that would let another program listen on the same port.
    allow_reuse_address = False
    request_queue_size = 32

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()


class UiServer:
    """``controller`` is an :class:`ahoy_launcher.control.Controller` (or anything shaped like it)."""

    def __init__(
        self,
        controller,
        *,
        lang: str = "en",
        icon: bytes | None = None,
        preview: dict | None = None,
        on_bye: Callable[[], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        port: int = 0,
    ) -> None:
        self.controller = controller
        self.lang = lang
        self.icon = icon
        self.preview = preview
        self.on_bye = on_bye
        self.clock = clock
        self.key = secrets.token_urlsafe(32)
        self._tickets: dict[str, float] = {}
        self._lock = threading.Lock()
        self.last_seen = 0.0  # when the page last asked for the status
        self.last_front = None  # when it last asked while its window was in front (it says so in a header)
        self._httpd = _Server((HOST, port), self._handler())
        self.port: int = self._httpd.server_address[1]
        self._thread: threading.Thread | None = None

    # ── life cycle ────────────────────────────────────

    @property
    def origin(self) -> str:
        return f"http://{HOST}:{self.port}"

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._httpd.serve_forever, name="ahoy-ui-server", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(5)
            self._thread = None
        self._httpd.server_close()

    def attended(self) -> bool:
        """Is the window in front right now (as far as its last status requests say)?"""
        return self.last_front is not None and self.clock() - self.last_front < FRONT_SECONDS

    # ── tickets ───────────────────────────────────────

    def new_ticket(self) -> str:
        ticket = secrets.token_urlsafe(32)
        now = self.clock()
        with self._lock:
            self._tickets = {known: until for known, until in self._tickets.items() if until > now}
            self._tickets[ticket] = now + TICKET_SECONDS
        return ticket

    def window_url(self) -> str:
        """The address for one new window. It works once."""
        return f"{self.origin}/?t={self.new_ticket()}"

    def _take_ticket(self, offered: str) -> bool:
        now = self.clock()
        found = None
        with self._lock:
            for known, until in self._tickets.items():
                # Every stored ticket is compared, each in constant time.
                if hmac.compare_digest(known.encode(), offered.encode()) and until > now:
                    found = known
            if found is not None:
                del self._tickets[found]
        return found is not None

    def _key_ok(self, offered: str | None) -> bool:
        return bool(offered) and hmac.compare_digest(self.key.encode(), (offered or "").encode("utf-8", "replace"))

    # ── actions ───────────────────────────────────────

    def _act(self, path: str, body: dict) -> dict:
        controller = self.controller
        if path == "/api/start":
            return {"ok": controller.request("start")}
        if path == "/api/stop":
            return {"ok": controller.request("stop")}
        if path == "/api/quit":
            return {"ok": controller.request("quit")}
        if path == "/api/folders/pick":
            return controller.pick_folder()
        if path == "/api/folders/confirm":
            return controller.confirm_pending()
        if path == "/api/folders/cancel":
            return controller.cancel_pending()
        if path == "/api/folders/remove":
            return controller.remove_folder(body["path"])
        if path == "/api/notice/dismiss":
            return controller.dismiss_notice()
        if path == "/api/agents/recheck":
            return {"ok": controller.recheck_agents()}
        if path == "/api/pairing":
            return controller.pairing()
        if path == "/api/autostart":
            return controller.set_autostart(body["enabled"])
        if path == "/api/notify":
            return controller.set_notify(body["enabled"])
        if path == "/api/logs/open":
            return controller.open_logs()
        if path == "/api/sessions/decide":
            return controller.session_decide(body["session"], body["request"], body["decision"])
        if path == "/api/sessions/stop":
            return controller.session_stop(body["session"])
        if path == "/api/bye":
            if self.on_bye is not None:
                self.on_bye()
            return {"ok": True}
        raise KeyError(path)

    # ── HTTP ──────────────────────────────────────────

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        ui = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "Ahoy"
            sys_version = ""
            timeout = 30

            def log_message(self, *args) -> None:  # addresses carry tickets: nothing is logged
                pass

            def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Cross-Origin-Resource-Policy", "same-origin")
                for name, value in (extra or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def _deny(self) -> None:
                self._send(403, b"Forbidden\n", "text/plain; charset=utf-8")

            def _expired(self) -> None:
                """The window was reloaded (its ticket is used up): say how to get a new one. No data."""
                title = html.escape(strings.text(ui.lang, "expired_title"))
                words = html.escape(strings.text(ui.lang, "expired_body"))
                page = (f'<!DOCTYPE html><html lang="{"zh-Hans" if ui.lang == "zh" else "en"}"><head><meta charset="utf-8">'
                        f"<title>Ahoy</title></head><body><h1>{title}</h1><p>{words}</p></body></html>")
                self._send(403, page.encode("utf-8"), "text/html; charset=utf-8",
                           {"Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'"})

            def _json(self, value: object, status: int = 200) -> None:
                self._send(status, json.dumps(value).encode("utf-8"), "application/json")

            def _from_here(self, *, changing: bool) -> bool:
                """Host, Origin and Sec-Fetch-Site say that this request was made by our own page."""
                if self.client_address[0] != HOST:
                    return False
                if (self.headers.get("Host") or "") != f"{HOST}:{ui.port}":
                    return False
                origin = self.headers.get("Origin")
                if origin is None:
                    if changing:
                        return False
                elif origin != ui.origin:
                    return False
                site = self.headers.get("Sec-Fetch-Site")
                if site is not None and site not in ("same-origin", "none"):
                    return False
                return True

            def do_GET(self) -> None:  # noqa: N802
                if not self._from_here(changing=False):
                    return self._deny()
                parts = urlsplit(self.path)
                if parts.path == "/":
                    ticket = (parse_qs(parts.query).get("t") or [""])[0]
                    if not ticket or not ui._take_ticket(ticket):
                        return self._expired()
                    nonce = secrets.token_urlsafe(16)
                    page = render_page(key=ui.key, lang=ui.lang, nonce=nonce, icon=ui.icon, preview=ui.preview)
                    return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8",
                                      {"Content-Security-Policy": content_policy(nonce)})
                if not ui._key_ok(self.headers.get(KEY_HEADER)):
                    return self._deny()
                if parts.path == "/api/status" and not parts.query:
                    ui.last_seen = ui.clock()
                    if self.headers.get(FRONT_HEADER) == "1":
                        ui.last_front = ui.last_seen
                    return self._json(ui.controller.status())
                if parts.path == "/api/sessions" and not parts.query:
                    return self._json(ui.controller.session_list())
                if parts.path == "/api/session":
                    # Exactly ?id=<id>&after=<number>: the id becomes part of an address on the task server.
                    try:
                        query = parse_qs(parts.query, strict_parsing=True, max_num_fields=2)
                    except ValueError:
                        query = {}
                    ids, afters = query.get("id") or [], query.get("after") or []
                    if (set(query) != {"id", "after"} or len(ids) != 1 or len(afters) != 1
                            or not _ID.match(ids[0]) or not _AFTER.match(afters[0])):
                        return self._json({"error": "unexpected fields"}, 400)
                    return self._json(ui.controller.session_detail(ids[0], int(afters[0])))
                return self._send(404, b"Not found\n", "text/plain; charset=utf-8")

            def do_POST(self) -> None:  # noqa: N802
                if not self._from_here(changing=True) or not ui._key_ok(self.headers.get(KEY_HEADER)):
                    return self._deny()
                fields = ACTIONS.get(self.path)
                if fields is None:
                    return self._send(404, b"Not found\n", "text/plain; charset=utf-8")
                if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
                    return self._json({"error": "body must be application/json"}, 415)
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = -1
                if not 0 <= length <= MAX_BODY:
                    return self._json({"error": "body too large"}, 413)
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    return self._json({"error": "body is not JSON"}, 400)
                if (not isinstance(body, dict) or set(body) != set(fields)
                        or any(type(body[name]) is not kind for name, kind in fields.items())):
                    return self._json({"error": "unexpected fields"}, 400)
                try:
                    result = ui._act(self.path, body)
                except Exception as exc:  # the page shows the state; details go to the log
                    try:
                        ui.controller.log(f"!! {self.path} failed: {exc.__class__.__name__}")
                    except Exception:
                        pass
                    return self._json({"error": "failed"}, 500)
                return self._json(result)

            def _refuse(self) -> None:
                self._deny()

            do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = _refuse  # noqa: N815

        return Handler
