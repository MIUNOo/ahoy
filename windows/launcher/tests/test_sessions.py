# SPDX-License-Identifier: AGPL-3.0-only
"""Sessions in the window: the mapping from what the task server says, the rules for untrusted text,
and Allow / Deny (``ahoy_launcher.sessions``). The task server here is ``fakes/fake_tasks.py``."""

from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from ahoy_launcher import control, sessions
from conftest import FAKES, free_port, wait_until

sys.path.insert(0, str(FAKES))
from fake_tasks import FakeTasks  # noqa: E402

NOW = 1_800_000_000.0
HOSTILE = [
    "<script>alert(1)</script>",
    "<img src=x onerror=alert(1)>",
    "[click](javascript:alert(1))",
    "<a href=\"javascript:alert(1)\">x</a>",
    "</script><script>fetch('http://192.168.1.20/')</script>",
    "![x](http://192.168.1.20/pixel.png)",
    "rm -rf build \u202e// txt.yrev-si-siht",
    "line one\r\nline two\x00\x07\x1b[31mred\x7f",
    "\u2066hidden\u2069 \u200bzero\ufeff",
    "x" * 50_000,
]


# ── untrusted text ────────────────────────────────────


def test_characters_that_change_what_is_seen_are_made_visible():
    shown = sessions.clean("rm -rf build \u202e// cod.yfitrev")
    assert "\u202e" not in shown and "<U+202E>" in shown
    assert sessions.clean("a\x00b\x1bc\x7fd\u0085e") == "a<U+0000>b<U+001B>c<U+007F>d<U+0085>e"
    for char in "\u200e\u200f\u061c\u202a\u202b\u202c\u202d\u2066\u2067\u2068\u2069\u200b\u2060\ufeff\U000e0041":
        assert char not in sessions.clean(f"a{char}b") and "<U+" in sessions.clean(f"a{char}b")
    assert sessions.clean("half \ud83d pair") == "half <U+D83D> pair"


def test_ordinary_text_is_left_alone():
    text = "修好登录测试 — naïve café 🙂\n\tindented\nعربى עברית"
    assert sessions.clean(text) == text
    assert sessions.clean("a\r\nb\rc\u2028d\u2029e") == "a\nb\nc\nd\ne"


def test_things_that_are_not_text_become_nothing():
    for value in (None, 7, ["<b>"], {"a": 1}, b"bytes"):
        assert sessions.clean(value) == ""
        assert sessions.one_line(value) == ""


def test_long_text_is_cut_with_a_mark_and_one_line_stays_one_line():
    assert sessions.clean("x" * 50, 10) == "x" * 9 + "…"
    assert sessions.one_line("a\n\n  b\tc") == "a b c"
    assert len(sessions.one_line("word " * 500)) == sessions.SUMMARY_CHARS


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_text_stays_text_everywhere(text):
    """Whatever the content, the page gets strings (never markup, never a nested structure) without
    hidden characters, and a serialised answer that cannot end a script element."""
    events = [
        {"seq": 1, "kind": "user_instruction", "payload": {"text": text, "images": [text]}},
        {"seq": 2, "kind": "assistant_text", "payload": {"text": text}},
        {"seq": 3, "kind": "tool_use", "payload": {"name": text, "tool_use_id": text, "input": {"command": text}}},
        {"seq": 4, "kind": "tool_use", "payload": {"name": "Odd", "input": {text: {"nested": text}}}},
        {"seq": 5, "kind": "tool_result", "payload": {"content": text, "is_error": text}},
        {"seq": 6, "kind": "error", "payload": {"message": text}},
        {"seq": 7, "kind": "file_diff", "payload": {"path": text, "added": text, "removed": -4}},
        {"seq": 8, "kind": "agent_image", "payload": {"images": [{"id": text}], "caption": text}},
        {"seq": 9, "kind": "result", "payload": {"duration_ms": text, "cost_usd": text}},
        {"seq": 10, "kind": text, "payload": {"text": text}},
    ]
    lines, top = sessions.lines_for(events)
    assert top == 10 and [line["seq"] for line in lines] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    row = sessions.session_row({"id": "s1", "title": text, "workdir": text, "status": text,
                                "provider_name": text, "model_label": text, "last_active_at": text}, text, NOW)
    request = sessions.request_view({"request_id": "r1", "kind": "confirm", "tool": text, "description": text,
                                     "input": {"command": text, text: [text]}, "options": [text]})

    def check(value):
        if isinstance(value, dict):
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif isinstance(value, str):
            assert not any(sessions._is_hidden(ord(char)) for char in value)
        else:
            assert value is None or isinstance(value, (bool, int))

    check({"lines": lines, "row": row, "request": request})
    for line in lines:      # flat: text fields only, no payload passed through
        assert all(not isinstance(value, (dict, list)) for value in line.values())
    assert row["state"] in sessions.STATES
    json.dumps({"lines": lines, "row": row, "request": request})


def test_a_tool_call_is_one_line_with_its_most_telling_argument_not_json():
    edit = {"seq": 4, "kind": "tool_use", "payload": {"name": "Edit", "tool_use_id": "u1", "input": {
        "file_path": "src/login.ts", "old_string": "a" * 5000, "new_string": "b" * 5000}}}
    assert sessions.line_for(edit) == {"seq": 4, "kind": "tool", "image_tool": False, "name": "Edit",
                                        "text": "src/login.ts", "use": "u1"}
    odd = sessions.line_for({"seq": 5, "kind": "tool_use", "payload": {"name": "Odd", "input": {"depth": 3, "all": True}}})
    assert odd["text"] == "depth, all" and "{" not in odd["text"]
    image = sessions.line_for({"seq": 6, "kind": "tool_use", "payload": {"name": sessions.IMAGE_TOOL, "input": {}}})
    assert image["image_tool"] is True and image["name"] == ""


def test_the_other_lines():
    assert sessions.line_for({"seq": 1, "kind": "assistant_text", "payload": {"text": "  \n "}}) is None
    assert sessions.line_for({"seq": 1, "kind": "permission_request", "payload": {"tool": "Bash"}}) is None
    assert sessions.line_for({"seq": 2, "kind": "permission_decision", "payload": {"allow": True}}) == {
        "seq": 2, "kind": "decision", "allow": True}
    assert sessions.line_for({"seq": 3, "kind": "result", "payload": {"duration_ms": 42_900, "cost_usd": 0.126}}) == {
        "seq": 3, "kind": "turn", "seconds": 42, "cost": "0.13"}
    result = sessions.line_for({"seq": 4, "kind": "tool_result", "payload": {
        "tool_use_id": "u1", "is_error": True, "content": "FAIL\n" + "x" * 9000}})
    assert result["error"] is True and len(result["text"]) == sessions.SUMMARY_CHARS
    assert len(result["detail"]) == sessions.DETAIL_CHARS and result["detail"].startswith("FAIL\n")
    assert sessions.line_for({"seq": 5, "kind": "change_summary", "payload": {"files": [], "added": 0}}) is None
    assert sessions.line_for({"seq": 5, "kind": "change_summary", "payload": {"files": [{}, {}], "added": 9, "removed": 2}}) == {
        "seq": 5, "kind": "changes", "files": 2, "added": 9, "removed": 2}
    assert sessions.line_for({"kind": "assistant_text", "payload": {"text": "no seq"}}) is None
    assert sessions.line_for("nonsense") is None


# ── the states and the order ──────────────────────────


@pytest.mark.parametrize("view, last, state", [
    ({"status": "waiting"}, None, "waiting"),
    ({"status": "running", "pending_permissions": 1}, None, "waiting"),   # the count arrived before the status
    ({"status": "running"}, "failed", "running"),
    ({"status": "idle", "unread_reports": 2}, "failed", "failed"),
    ({"status": "idle", "unread_reports": 2}, "done", "unread"),
    ({"status": "idle"}, "done", "idle"),
    ({"status": "idle"}, "cancelled", "idle"),
    ({"status": "something new"}, None, "idle"),
    ({}, None, "idle"),
])
def test_states_come_from_what_the_task_server_has(view, last, state):
    assert sessions.session_state(view, last) == state


def test_a_row_and_the_order_of_the_list():
    def view(sid, status, ago, **more):
        from datetime import datetime, timezone

        stamp = datetime.fromtimestamp(NOW - ago, timezone.utc).isoformat(timespec="seconds")
        return {"id": sid, "title": f"title {sid}", "workdir": "D:\\code\\acme-web", "status": status,
                "last_active_at": stamp, "provider_name": "Claude", "model_label": "Sonnet 4.5", **more}

    rows = [sessions.session_row(item, None, NOW) for item in (
        view("old-idle", "idle", 90_000), view("new-running", "running", 5),
        view("old-waiting", "waiting", 4000, pending_permissions=2), view("mid-idle", "idle", 600),
        view("new-waiting", "waiting", 30),
    )]
    assert [row["id"] for row in sessions.sort_rows(rows)] == [
        "new-waiting", "old-waiting", "new-running", "mid-idle", "old-idle"]
    row = rows[2]
    assert row == {"id": "old-waiting", "title": "title old-waiting", "folder": "D:\\code\\acme-web",
                   "state": "waiting", "waiting": 2, "unread": 0, "age": 4000, "agent": "Claude · Sonnet 4.5"}
    assert sessions.session_row({"id": "../etc", "title": "x"}) is None
    assert sessions.session_row({"title": "no id"}) is None
    assert sessions.session_row(view("s", "idle", 0, last_active_at="yesterday-ish"), None, NOW)["age"] is None
    assert sessions.last_task_statuses([{"session_id": "a", "status": "failed"}, {"session_id": "a", "status": "done"},
                                        {"session_id": 3}, "x"]) == {"a": "failed"}


# ── a waiting request ─────────────────────────────────


def test_a_request_shows_the_whole_command():
    command = "\n".join(f"step-{index} --flag value" for index in range(400))
    view = sessions.request_view({"request_id": "req1", "session_id": "s1", "kind": "confirm", "tool": "Bash",
                                  "description": "run the command step-0 …", "input": {"timeout": 5, "command": command}})
    assert view["fields"][0] == {"name": "command", "value": command}      # first, and whole
    assert view["fields"][1] == {"name": "timeout", "value": "5"}
    assert view["complete"] is True and view["answerable"] is True


def test_a_request_too_long_to_show_is_marked_and_shows_nothing_half():
    view = sessions.request_view({"request_id": "req1", "kind": "confirm", "tool": "Bash", "description": "run",
                                  "input": {"command": "x" * (sessions.REQUEST_CHARS + 1)}})
    assert view["complete"] is False and view["fields"] == []


def test_a_plan_and_a_question():
    plan = sessions.request_view({"request_id": "req2", "kind": "plan", "tool": "ExitPlanMode", "plan_text": "1. do\n2. check",
                                  "input": {"plan": "1. do\n2. check"}})
    assert plan["plan"] == "1. do\n2. check" and plan["fields"] == [] and plan["answerable"] is True
    choice = sessions.request_view({"request_id": "req3", "kind": "choice", "question": "Which one?",
                                    "options": ["left", "right", 3]})
    assert choice["options"] == ["left", "right"] and choice["answerable"] is False
    assert sessions.request_view({"request_id": "bad id!"}) is None
    assert sessions.request_view(None) is None


# ── against a task server (the stand-in) ──────────────


def _session(sid="s1", status="waiting", **more):
    return {"id": sid, "title": "Fix the login test", "workdir": "D:\\code\\acme-web", "status": status,
            "last_active_at": "2027-01-15T08:00:00+00:00", "pending_permissions": 1 if status == "waiting" else 0,
            "unread_reports": 0, "provider_name": "Claude", "model_label": "Sonnet 4.5", **more}


def _request(rid="reqA", command="rm -rf build", sid="s1"):
    return {"request_id": rid, "task_id": "t1", "session_id": sid, "kind": "confirm", "tool": "Bash",
            "tool_use_id": "u9", "description": f"run the command {command}", "input": {"command": command},
            "question": "", "options": [], "dropped": 0, "plan_text": None}


@pytest.fixture
def tasks(tmp_path):
    fake = FakeTasks(tmp_path / "home")
    fake.root.mkdir()
    fake.token = fake.ensure_token()
    fake.save({"sessions": [_session()], "tasks": [{"session_id": "s1", "status": "needs_confirm"}],
               "events": {"s1": [{"seq": 1, "kind": "user_instruction", "payload": {"text": "Fix it"}},
                                 {"seq": 2, "kind": "assistant_text", "payload": {"text": "Looking."}}]},
               "requests": [_request()]})
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake.port = server.server_address[1]
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def window(tasks):
    said: list[str] = []
    later = iter(range(0, 10_000_000, 10))                   # every look at the clock is "later": no caching
    found = sessions.Sessions(lambda: sessions.TaskApi(tasks.port, tasks.token_file), log=said.append,
                              clock=lambda: float(next(later)), wall=lambda: NOW)
    found.said = said
    return found


def test_the_list_the_conversation_and_the_request(window, tasks):
    listed = window.list()
    assert listed["ok"] is True and listed["waiting"] == 1
    assert [row["id"] for row in listed["sessions"]] == ["s1"]
    detail = window.detail("s1", 0)
    assert [line["kind"] for line in detail["lines"]] == ["user", "agent"] and detail["next"] == 2
    assert detail["requests"][0]["id"] == "reqA"
    assert detail["requests"][0]["fields"] == [{"name": "command", "value": "rm -rf build"}]
    assert window.detail("s1", 2)["lines"] == []           # nothing new
    scenario = tasks.load()
    scenario["events"]["s1"].append({"seq": 3, "kind": "assistant_text", "payload": {"text": "Found it."}})
    tasks.save(scenario)
    more = window.detail("s1", 2)
    assert [line["text"] for line in more["lines"]] == ["Found it."] and more["next"] == 3


def test_only_listed_sessions_and_well_formed_ids_reach_the_task_server(window, tasks):
    for bad in ("../health", "s1/../../tasks", "s1?x=1", "", "s 1", "x" * 65, None, 7):
        assert window.detail(bad, 0) == {"ok": False, "reason": "unknown"}
    assert window.detail("s1", -1)["ok"] is False
    assert window.detail("s1", "0")["ok"] is False
    assert window.detail("nope", 0) == {"ok": False, "reason": "unknown"}
    seen = [json.loads(line)["path"] for line in tasks.seen.read_text(encoding="utf-8").splitlines()]
    assert all(path in ("/sessions", "/tasks") for path in seen)


def test_reading_never_sends_the_console_token(window, tasks):
    window.list()
    window.detail("s1", 0)
    assert all(json.loads(line)["token"] is False for line in tasks.seen.read_text(encoding="utf-8").splitlines())


def test_allow_goes_through_the_console_door_with_the_token(window, tasks):
    window.list()
    window.detail("s1", 0)
    assert window.decide("s1", "reqA", "allow") == {"result": "allowed"}
    assert tasks.decisions() == [{"request": "reqA", "decision": "allow", "door": "console", "status": 200}]
    assert tasks.load()["requests"] == []
    assert tasks.token not in json.dumps(window.said)
    assert window.said == ["Request allowed on this computer."]


def test_deny(window, tasks):
    window.detail("s1", 0)
    assert window.decide("s1", "reqA", "deny") == {"result": "denied"}
    assert tasks.decisions()[0]["decision"] == "deny"


def test_a_request_answered_on_the_phone_meanwhile_is_stale_and_nothing_else_is_approved(window, tasks):
    """The race: the window shows request A; the phone answers it; the agent goes on and asks for
    something else (B) in the same session; then the user clicks Allow on what is still on screen."""
    window.detail("s1", 0)                                  # A is on screen
    assert tasks.decide("reqA", "allow", "phone") == 200    # the phone was first
    scenario = tasks.load()
    scenario["requests"] = [_request("reqB", "git push --force")]
    tasks.save(scenario)
    assert window.decide("s1", "reqA", "allow") == {"result": "stale"}
    assert [entry["door"] for entry in tasks.decisions()] == ["phone"]          # nothing was even sent
    assert [item["request_id"] for item in tasks.load()["requests"]] == ["reqB"]  # B still waits
    assert window.decide("s1", "reqB", "allow") == {"result": "refused"}       # B was never shown here
    assert [item["request_id"] for item in tasks.load()["requests"]] == ["reqB"]


def test_the_task_server_has_the_last_word_on_a_race(window, tasks, monkeypatch):
    """The phone answers between the launcher's look and its answer: the task server says 409."""
    window.detail("s1", 0)
    real = sessions.TaskApi.decide

    def late(self, request_id, decision):
        tasks.decide(request_id, "deny", "phone")
        return real(self, request_id, decision)

    monkeypatch.setattr(sessions.TaskApi, "decide", late)
    assert window.decide("s1", "reqA", "allow") == {"result": "stale"}
    assert [(entry["door"], entry["status"]) for entry in tasks.decisions()] == [("phone", 200), ("console", 409)]


def test_a_request_that_timed_out_is_stale(window, tasks):
    window.detail("s1", 0)
    scenario = tasks.load()
    scenario["requests"] = []
    tasks.save(scenario)
    assert window.decide("s1", "reqA", "deny") == {"result": "stale"}
    assert tasks.decisions() == []


def test_only_what_this_window_showed_for_that_session_can_be_answered(window, tasks):
    scenario = tasks.load()
    scenario["sessions"].append(_session("s2"))
    scenario["requests"].append(_request("reqZ", "del /s *", "s2"))
    tasks.save(scenario)
    assert window.decide("s1", "reqA", "allow") == {"result": "refused"}       # not shown yet
    window.detail("s1", 0)
    assert window.decide("s1", "reqZ", "allow") == {"result": "refused"}       # another session's, never shown
    assert window.decide("s2", "reqA", "allow") == {"result": "refused"}       # shown, but for s1
    for session, request, decision in (("s1", "reqA", "allow_always"), ("s1", "reqA", "yes"), ("s1", "req/../A", "allow"),
                                       ("../s1", "reqA", "allow"), (None, "reqA", "allow"), ("s1", None, "allow")):
        assert window.decide(session, request, decision) == {"result": "refused"}
    assert tasks.decisions() == []
    assert len(tasks.load()["requests"]) == 2


def test_what_was_not_shown_in_full_can_be_denied_but_not_allowed(window, tasks):
    scenario = tasks.load()
    scenario["requests"] = [_request("reqL", "x" * (sessions.REQUEST_CHARS + 10)),
                            {**_request("reqQ"), "kind": "choice", "question": "Which?", "options": ["a", "b"]}]
    tasks.save(scenario)
    shown = {item["id"]: item for item in window.detail("s1", 0)["requests"]}
    assert shown["reqL"]["complete"] is False and shown["reqQ"]["answerable"] is False
    assert window.decide("s1", "reqL", "allow") == {"result": "refused"}
    assert window.decide("s1", "reqQ", "allow") == {"result": "refused"}
    assert tasks.decisions() == []
    assert window.decide("s1", "reqL", "deny") == {"result": "denied"}


def test_without_the_token_nothing_is_approved(window, tasks):
    window.detail("s1", 0)
    tasks.token_file.write_text("wrong-token-" + "0" * 40, encoding="utf-8")
    real = tasks.ensure_token
    tasks.ensure_token = lambda: tasks.token             # the task server keeps the token it started with
    assert window.decide("s1", "reqA", "allow") == {"result": "failed"}
    assert tasks.decisions()[-1]["status"] == 403 and len(tasks.load()["requests"]) == 1
    tasks.ensure_token = real
    tasks.token_file.unlink()
    assert window.decide("s1", "reqA", "allow") == {"result": "failed"}
    assert "wrong-token" not in json.dumps(window.said) and tasks.token not in json.dumps(window.said)


def test_the_token_is_not_sent_to_a_redirect_and_no_proxy_is_used(tmp_path, monkeypatch):
    got: list[dict] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            got.append({"path": self.path, "token": self.headers.get("X-Console-Token")})
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_GET = do_POST  # noqa: N815

        def log_message(self, *args):
            pass

    class Redirecting(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            # Read the body first: answering while it is still unread makes Windows reset
            # the connection now and then, and the client then sees "unreachable", not 307.
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{other.server_address[1]}/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    other = ThreadingHTTPServer(("127.0.0.1", 0), Elsewhere)
    first = ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    for server in (other, first):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    token_file = tmp_path / "console_token"
    token_file.write_text("t" * 43, encoding="utf-8")
    # A proxy from the environment must not see requests to this computer either.
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{other.server_address[1]}")
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{other.server_address[1]}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    try:
        api = sessions.TaskApi(first.server_address[1], token_file)
        with pytest.raises(sessions.Refused) as refused:
            api.decide("reqA", "allow")
        assert refused.value.status == 307
        assert got == []
    finally:
        for server in (other, first):
            server.shutdown()
            server.server_close()


def test_a_task_server_that_is_not_there(tmp_path):
    from conftest import free_port

    window = sessions.Sessions(lambda: sessions.TaskApi(free_port(), tmp_path / "console_token", timeout=1.0))
    assert window.list() == {"ok": False, "reason": "unreachable"}
    assert window.detail("s1", 0) == {"ok": False, "reason": "unknown"}
    assert window.decide("s1", "reqA", "allow") == {"result": "refused"}


def test_a_long_conversation_opens_on_its_end(window, tasks):
    scenario = tasks.load()
    scenario["events"]["s1"] = [{"seq": index, "kind": "assistant_text", "payload": {"text": f"step {index}"}}
                                for index in range(1, 1001)]
    tasks.save(scenario)
    detail = window.detail("s1", 0)
    assert len(detail["lines"]) == sessions.FIRST_LINES and detail["earlier"] is True
    assert detail["lines"][-1]["text"] == "step 1000" and detail["next"] == 1000


# ── through the controller: only while the services run ──


def test_the_controller_answers_only_while_running_and_forgets_on_stop(paths, fake_services, make_ctx):
    found = control.Controller(make_ctx())
    found.start_worker()
    try:
        assert found.session_list() == {"ok": False, "reason": "stopped"}
        assert found.session_detail("s1", 0) == {"ok": False, "reason": "stopped"}
        assert found.session_decide("s1", "reqA", "allow") == {"result": "stopped"}
        fake = FakeTasks(paths.root)
        fake.save({"sessions": [_session()], "tasks": [], "events": {"s1": []}, "requests": [_request()]})
        found.request("start")
        assert wait_until(lambda: found.phase == "running", 40)
        assert found.session_list()["waiting"] == 1
        assert found.session_detail("s1", 0)["requests"][0]["id"] == "reqA"
        status = json.dumps(found.status())
        assert fake.token_file.read_text(encoding="utf-8").strip() not in status
        found.request("stop")
        assert wait_until(lambda: found.phase == "stopped", 40)
        assert found.session_decide("s1", "reqA", "allow") == {"result": "stopped"}
        found.request("start")
        assert wait_until(lambda: found.phase == "running", 40)
        # What was on screen before the stop cannot be answered after it: it has to be shown again.
        assert found.session_decide("s1", "reqA", "allow") == {"result": "refused"}
        assert found.session_detail("s1", 0)["ok"] is True
        assert found.session_decide("s1", "reqA", "allow") == {"result": "allowed"}
        assert fake.decisions() == [{"request": "reqA", "decision": "allow", "door": "console", "status": 200}]
        assert fake.token_file.read_text(encoding="utf-8").strip() not in found.ctx.console.text
    finally:
        found.shutdown()


def test_the_task_service_is_asked_in_the_language_of_the_window(tasks):
    """English window: every request carries ``X-Speech-Lang: en`` (names of AI providers, error texts)."""
    def seen():
        return [json.loads(line) for line in tasks.seen.read_text(encoding="utf-8").splitlines()]

    sessions.Sessions(lambda: sessions.TaskApi(tasks.port, tasks.token_file, lang="en")).list()
    assert seen() and all(entry["lang"] == "en" for entry in seen())
    tasks.seen.unlink()
    sessions.Sessions(lambda: sessions.TaskApi(tasks.port, tasks.token_file, lang="zh")).list()
    assert seen() and all(entry["lang"] == "" for entry in seen())


# ── Stop ──────────────────────────────────────────────


def _stops(tasks):
    return [entry for entry in tasks.decisions() if entry.get("stop")]


def test_stop_a_session_that_waits_and_then_there_is_nothing_left_to_stop(window, tasks):
    window.list()
    assert window.stop("s1") == {"result": "stopped"}
    assert _stops(tasks) == [{"session": "s1", "stop": True, "door": "console", "status": 200, "stopped": 1}]
    scenario = tasks.load()
    assert scenario["sessions"][0]["status"] == "idle" and scenario["requests"] == []
    assert window.list()["waiting"] == 0                                  # the list is asked again, not remembered
    # A second click, or a session that finished or was stopped on the phone meanwhile: a plain "stale".
    assert window.stop("s1") == {"result": "stale"}
    assert [entry["stopped"] for entry in _stops(tasks)] == [1, 0]
    assert tasks.token not in json.dumps(window.said) and "Session stopped on this computer." in window.said


def test_stop_forgets_the_request_that_was_on_screen(window, tasks):
    window.detail("s1", 0)
    assert window.stop("s1") == {"result": "stopped"}
    assert window.decide("s1", "reqA", "allow") == {"result": "refused"}
    assert [entry for entry in tasks.decisions() if not entry.get("stop")] == []


def test_stop_only_for_a_session_the_task_service_listed_here(window, tasks):
    assert window.stop("s1") == {"result": "refused"}                     # nothing was listed yet
    window.list()
    for bad in ("s2", "", "s1/../s2", "s 1", None, 7, "x" * 65):
        assert window.stop(bad) == {"result": "refused"}, bad
    assert _stops(tasks) == []
    scenario = tasks.load()
    scenario["sessions"] = []                                             # it was archived on the phone meanwhile
    tasks.save(scenario)
    assert window.stop("s1") == {"result": "stale"}
    assert tasks.load()["requests"] != []                                 # the stand-in changed nothing


def test_stop_needs_the_console_token(window, tasks):
    window.list()
    tasks.token_file.write_text("another-installs-token-" + "0" * 30, encoding="utf-8")
    tasks.ensure_token = lambda: tasks.token
    assert window.stop("s1") == {"result": "failed"}
    assert [entry["status"] for entry in _stops(tasks)] == [403]
    assert tasks.load()["sessions"][0]["status"] == "waiting"
    tasks.token_file.unlink()                                             # no token at all: nothing is even sent
    assert window.stop("s1") == {"result": "failed"}
    assert len(_stops(tasks)) == 1


def test_stop_when_the_task_service_does_not_answer(tmp_path, tasks):
    found = sessions.Sessions(lambda: sessions.TaskApi(tasks.port, tasks.token_file))
    found.list()
    found._api = lambda: sessions.TaskApi(free_port(), tasks.token_file, timeout=1.0)
    assert found.stop("s1") == {"result": "failed"}


def test_the_controller_stops_a_session_only_while_running(paths, fake_services, make_ctx):
    found = control.Controller(make_ctx())
    found.start_worker()
    try:
        assert found.session_stop("s1") == {"result": "failed"}
        fake = FakeTasks(paths.root)
        fake.save({"sessions": [_session(status="running")], "tasks": [], "events": {"s1": []}, "requests": []})
        found.request("start")
        assert wait_until(lambda: found.phase == "running", 40)
        assert found.session_stop("s1") == {"result": "refused"}           # not listed in this window yet
        assert found.session_list()["sessions"][0]["state"] == "running"
        assert found.session_stop("s1") == {"result": "stopped"}
        assert found.session_list()["sessions"][0]["state"] == "idle"
        assert found.session_stop("s1") == {"result": "stale"}
        assert fake.token_file.read_text(encoding="utf-8").strip() not in found.ctx.console.text
    finally:
        found.shutdown()
