# SPDX-License-Identifier: AGPL-3.0-only
"""A stand-in for the task server's session endpoints, for the launcher's tests.

It answers from one JSON file (``sessions.json`` in the settings folder), read again for every
request, so that a test changes what "the task server" knows by rewriting that file:

    {"sessions": [...], "tasks": [...], "events": {"<session id>": [...]}, "requests": [...]}

in the shapes of ``task_server.api``. Answering a request works like the real thing as far as the
launcher can tell: ``POST /console/permissions/{id}`` needs the console token from
``data/console_token`` and no trace of a browser (403 otherwise), ``POST /permissions/{id}`` is the
phone's door without a token, and both answer 409 when the request is not waiting any more.
``POST /console/sessions/{id}/cancel`` (the same token) stops a session that runs or waits and says
how many tasks it stopped. Every answer and every refusal is written to ``decisions.jsonl``, with
the door it came through and whether the token was right, never the token itself.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

EMPTY = {"sessions": [], "tasks": [], "events": {}, "requests": []}
_LOCK = threading.Lock()


class FakeTasks:
    def __init__(self, root: Path, health: dict | None = None) -> None:
        self.root = Path(root)
        self.scenario = self.root / "sessions.json"
        self.token_file = self.root / "data" / "console_token"
        self.record = self.root / "decisions.jsonl"
        self.seen = self.root / "requests-seen.jsonl"
        self.health = health or {"ok": True}

    def ensure_token(self) -> str:
        try:
            token = self.token_file.read_text(encoding="utf-8").strip()
            if len(token) >= 32:
                return token
        except OSError:
            pass
        token = secrets.token_urlsafe(32)
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(token, encoding="utf-8")
        return token

    def load(self) -> dict:
        try:
            found = json.loads(self.scenario.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            found = {}
        return {**EMPTY, **(found if isinstance(found, dict) else {})}

    def save(self, scenario: dict) -> None:
        tmp = self.scenario.with_suffix(".tmp")
        tmp.write_text(json.dumps(scenario, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.scenario)

    def decisions(self) -> list[dict]:
        try:
            return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines() if line.strip()]
        except OSError:
            return []

    def _note(self, path: Path, entry: dict) -> None:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")

    def decide(self, request_id: str, decision: str, door: str) -> int:
        """Answer a waiting request: 200, or 409 when it is not waiting."""
        with _LOCK:
            scenario = self.load()
            found = next((item for item in scenario["requests"] if item.get("request_id") == request_id), None)
            if found is None:
                self._note(self.record, {"request": request_id, "decision": decision, "door": door, "status": 409})
                return 409
            scenario["requests"] = [item for item in scenario["requests"] if item is not found]
            session_id = found.get("session_id")
            events = scenario["events"].setdefault(session_id, [])
            events.append({"seq": max([event["seq"] for event in events] or [0]) + 1, "kind": "permission_decision",
                           "payload": {"allow": decision == "allow"}})
            for session in scenario["sessions"]:
                if session.get("id") == session_id:
                    session["pending_permissions"] = sum(
                        1 for item in scenario["requests"] if item.get("session_id") == session_id)
                    if not session["pending_permissions"]:
                        session["status"] = "running" if decision == "allow" else "idle"
            self.save(scenario)
            self._note(self.record, {"request": request_id, "decision": decision, "door": door, "status": 200})
            return 200

    def stop(self, session_id: str) -> int | None:
        """Stop a session: how many tasks were stopped (0 = nothing was running), None = no such session."""
        with _LOCK:
            scenario = self.load()
            session = next((item for item in scenario["sessions"] if item.get("id") == session_id), None)
            if session is None:
                self._note(self.record, {"session": session_id, "stop": True, "door": "console", "status": 404})
                return None
            stopped = 1 if session.get("status") in ("running", "waiting") else 0
            if stopped:
                session["status"], session["pending_permissions"] = "idle", 0
                scenario["requests"] = [item for item in scenario["requests"] if item.get("session_id") != session_id]
                for task in scenario["tasks"]:
                    if task.get("session_id") == session_id:
                        task["status"] = "cancelled"
                self.save(scenario)
            self._note(self.record, {"session": session_id, "stop": True, "door": "console", "status": 200,
                                     "stopped": stopped})
            return stopped

    def handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, value, status=200):
                body = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path == "/health":
                    return self._json(fake.health)
                fake._note(fake.seen, {"at": time.time(), "path": parts.path,
                                       "token": "x-console-token" in {name.lower() for name in self.headers},
                                       "lang": self.headers.get("X-Speech-Lang") or ""})
                scenario = fake.load()
                if parts.path == "/sessions":
                    return self._json(scenario["sessions"])
                if parts.path == "/tasks":
                    return self._json(scenario["tasks"])
                if parts.path == "/permissions":
                    return self._json({"requests": scenario["requests"]})
                found = re.fullmatch(r"/sessions/([^/]+)(/transcript)?", parts.path)
                if found:
                    session = next((item for item in scenario["sessions"] if item.get("id") == found.group(1)), None)
                    if session is None:
                        return self._json({"detail": "no such session"}, 404)
                    if not found.group(2):
                        return self._json(session)
                    after = int((parse_qs(parts.query).get("after") or ["0"])[0])
                    events = [event for event in scenario["events"].get(found.group(1), []) if event["seq"] > after]
                    return self._json({"session_id": found.group(1), "events": events})
                return self._json({"detail": "not found"}, 404)

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                try:
                    body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                except ValueError:
                    body = {}
                decision = body.get("decision") if isinstance(body, dict) else None
                console = re.fullmatch(r"/console/permissions/([^/]+)", self.path)
                phone = re.fullmatch(r"/permissions/([^/]+)", self.path)
                stop = re.fullmatch(r"/console/sessions/([^/]+)/cancel", self.path)
                offered = self.headers.get("X-Console-Token") or ""
                browser = any(name in self.headers for name in ("Origin", "Sec-Fetch-Site", "X-Forwarded-For"))
                if stop:
                    if not secrets.compare_digest(offered.encode(), fake.ensure_token().encode()) or browser:
                        fake._note(fake.record, {"session": stop.group(1), "stop": True, "door": "console",
                                                 "status": 403})
                        return self._json({"detail": "console only", "code": "console_only"}, 403)
                    stopped = fake.stop(stop.group(1))
                    if stopped is None:
                        return self._json({"detail": "no such session"}, 404)
                    return self._json({"stopped": stopped, "spoken": "", "session_id": stop.group(1)})
                if console:
                    if not secrets.compare_digest(offered.encode(), fake.ensure_token().encode()) or browser:
                        fake._note(fake.record, {"request": console.group(1), "decision": decision,
                                                 "door": "console", "status": 403})
                        return self._json({"detail": "console only", "code": "console_only"}, 403)
                    if decision not in ("allow", "deny"):
                        return self._json({"detail": "bad decision"}, 422)
                    status = fake.decide(console.group(1), decision, "console")
                    return self._json({"spoken": "", "status": "running"} if status == 200 else {"detail": "gone"}, status)
                if phone:
                    if decision not in ("allow", "deny", "allow_always"):
                        return self._json({"detail": "bad decision"}, 422)
                    status = fake.decide(phone.group(1), decision, "phone")
                    return self._json({"spoken": ""} if status == 200 else {"detail": "gone"}, status)
                return self._json({"detail": "not found"}, 404)

        return Handler
