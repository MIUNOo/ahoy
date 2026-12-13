# SPDX-License-Identifier: AGPL-3.0-only
"""The notice at the tray icon for a session that starts waiting for approval (``ahoy_launcher.notify``)."""

from __future__ import annotations

import json
import threading
from http.server import ThreadingHTTPServer

import pytest

from ahoy_launcher import control, notify, sessions, strings, tray, uiserver
from test_sessions import FakeTasks, _request, _session
from test_uiserver import request


def req(request_id="reqA", session="s1", kind="confirm", tool="Bash"):
    return {"id": request_id, "session": session, "kind": kind, "tool": tool}


def look(watch, waiting, attended=False, enabled=True):
    return [notice.request for notice in watch.step(waiting, attended=attended, enabled=enabled)]


# ── which requests get a notice ───────────────────────


def test_a_request_is_announced_once_at_the_second_look():
    watch = notify.ApprovalWatch()
    assert look(watch, [req()]) == []            # just appeared: it may be answered on the iPhone at once
    assert look(watch, [req()]) == ["reqA"]
    for _ in range(5):
        assert look(watch, [req()]) == []        # still waiting: said once, not again
    assert look(watch, []) == []
    assert look(watch, [req()]) == [] and look(watch, [req()]) == []   # the same id never comes back with a notice


def test_a_request_answered_on_the_phone_before_the_second_look_says_nothing():
    watch = notify.ApprovalWatch()
    assert look(watch, [req()]) == []
    assert look(watch, []) == []                 # answered meanwhile
    assert look(watch, []) == []
    # A later request of the same session is a new one and gets its own notice.
    assert look(watch, [req("reqB")]) == [] and look(watch, [req("reqB")]) == ["reqB"]


def test_each_request_gets_its_own_notice():
    watch = notify.ApprovalWatch()
    look(watch, [req("r1", "s1"), req("r2", "s2")])
    assert look(watch, [req("r1", "s1"), req("r2", "s2"), req("r3", "s1")]) == ["r1", "r2"]
    assert look(watch, [req("r1", "s1"), req("r2", "s2"), req("r3", "s1")]) == ["r3"]


def test_nothing_while_the_window_is_in_front_and_not_later_either():
    watch = notify.ApprovalWatch()
    assert look(watch, [req()], attended=True) == []
    assert look(watch, [req()], attended=True) == []
    # The user saw it in the window; closing the window afterwards does not bring a notice.
    assert look(watch, [req()]) == [] and look(watch, [req()]) == []
    # A request that arrives after the window went behind is announced.
    assert look(watch, [req(), req("reqB")]) == [] and look(watch, [req(), req("reqB")]) == ["reqB"]


def test_the_toggle_switches_notices_off():
    watch = notify.ApprovalWatch()
    assert look(watch, [req()], enabled=False) == [] and look(watch, [req()], enabled=False) == []
    assert look(watch, [req()]) == []            # switched on again: what waited before is not announced
    assert look(watch, [req(), req("reqB")]) == [] and look(watch, [req(), req("reqB")]) == ["reqB"]


def test_an_unreachable_task_service_changes_nothing():
    watch = notify.ApprovalWatch()
    assert look(watch, [req()]) == []
    assert look(watch, None) == []
    assert look(watch, [req()]) == ["reqA"]


def test_the_memory_is_bounded():
    watch = notify.ApprovalWatch(settle=1)
    for index in range(notify.REMEMBERED + 50):
        assert look(watch, [req(f"r{index}")]) == [f"r{index}"]
    assert len(watch._done) == notify.REMEMBERED and watch._looks == {}


# ── what a notice says ────────────────────────────────


def test_the_notice_names_the_session_and_the_tool_and_nothing_else():
    def text(key, **values):
        return strings.text("en", key, **values)

    notice = notify.Notice("reqA", "s1", "confirm", "Bash")
    assert notify.notice_text(text, notice, "Fix the login test") == (
        "Fix the login test needs your approval", "Tool: Bash. Click to open the session in Ahoy.")
    assert notify.notice_text(text, notice, "")[0] == "New session needs your approval"
    plan = notify.notice_text(text, notify.Notice("r", "s1", "plan", "ExitPlanMode"), "Refactor")
    assert plan == ("Refactor needs your approval", "The agent proposes a plan. Click to read it in Ahoy.")
    choice = notify.notice_text(text, notify.Notice("r", "s1", "choice", "AskUserQuestion"), "Refactor")
    assert choice == ("Refactor has a question for you", "Answer it in Ahoy on the iPhone.")
    chinese = notify.notice_text(lambda key, **values: strings.text("zh", key, **values), notice, "修登录测试")
    assert chinese == ("修登录测试 等你批准", "工具：Bash。点这里在 Ahoy 里打开这个会话。")


@pytest.fixture
def tasks(tmp_path):
    fake = FakeTasks(tmp_path / "home")
    fake.root.mkdir()
    fake.token = fake.ensure_token()
    fake.save({"sessions": [_session(title="Fix the login test‮\x07")], "tasks": [], "events": {"s1": []},
               "requests": [_request(command="curl -H 'Authorization: Bearer sk-SECRET' https://example.com")]})
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake.handler())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    fake.port = server.server_address[1]
    yield fake
    server.shutdown()
    server.server_close()


def test_what_is_read_for_a_notice_has_no_command_in_it(tasks):
    window = sessions.Sessions(lambda: sessions.TaskApi(tasks.port, tasks.token_file))
    waiting = window.waiting_requests()
    assert waiting == [{"id": "reqA", "session": "s1", "kind": "confirm", "tool": "Bash"}]
    assert "SECRET" not in json.dumps(waiting) and "curl" not in json.dumps(waiting)
    # The title is untrusted text too: characters that reorder or hide text are made visible.
    assert window.title_of("s1") == "Fix the login test<U+202E><U+0007>"
    assert window.title_of("nope") == "" and window.title_of("../x") == ""
    gone = sessions.Sessions(lambda: sessions.TaskApi(1, tasks.token_file, timeout=0.5))
    assert gone.waiting_requests() is None and gone.title_of("s1") == ""


# ── the thread around it ──────────────────────────────


class Scene:
    def __init__(self):
        self.running, self.attended, self.enabled = True, False, True
        self.waiting: list[dict] | None = [req()]
        self.shown: list[tuple[str, str]] = []
        self.notifier = notify.Notifier(
            running=lambda: self.running, waiting=lambda: self.waiting, title_of=lambda session: f"title of {session}",
            attended=lambda: self.attended, enabled=lambda: self.enabled,
            show=lambda notice, title: self.shown.append((notice.request, title)), interval=0.01)


def test_the_notifier_shows_one_notice_per_request():
    scene = Scene()
    for _ in range(4):
        scene.notifier.look()
    assert scene.shown == [("reqA", "title of s1")]


def test_nothing_is_asked_while_ahoy_is_stopped_and_what_was_seen_is_forgotten():
    scene = Scene()
    scene.notifier.look()
    scene.running = False
    for _ in range(3):
        scene.notifier.look()
    assert scene.notifier.asked == 1 and scene.shown == []
    scene.running = True
    scene.notifier.look()
    assert scene.shown == []                    # a first look again after the restart
    scene.notifier.look()
    assert scene.shown == [("reqA", "title of s1")]


def test_a_notice_that_cannot_be_shown_does_not_stop_the_check():
    scene = Scene()
    said: list[str] = []
    scene.notifier.show = lambda notice, title: (_ for _ in ()).throw(RuntimeError("no tray"))
    scene.notifier.log = said.append
    scene.notifier.look()
    scene.notifier.look()
    assert said == ["!! could not show a notice: RuntimeError"]


def test_the_thread_starts_and_stops():
    scene = Scene()
    scene.notifier.start()
    from conftest import wait_until

    assert wait_until(lambda: scene.shown == [("reqA", "title of s1")], 10)
    scene.notifier.stop()
    assert not scene.notifier._thread.is_alive()


# ── the toggle, the window in front, the click ────────


def test_the_toggle_is_on_until_switched_off_and_is_remembered(make_ctx):
    ctx = make_ctx()
    found = control.Controller(ctx)
    assert found.status()["notify"] == {"supported": False, "enabled": True}
    found.notify_supported = True
    assert found.set_notify(False) == {"result": "ok", "enabled": False}
    assert found.status()["notify"] == {"supported": True, "enabled": False}
    assert control.Controller(ctx).prefs.get("notify_approval") is False      # read back from ui.json
    assert found.set_notify(True)["enabled"] is True
    assert control.Prefs(ctx.paths.ui_prefs).get("notify_approval") is True
    assert found.waiting_requests() is None                                   # Ahoy is not running: nothing is asked


def test_a_clicked_notice_makes_the_window_open_on_that_session_for_a_while(make_ctx):
    now = [100.0]
    found = control.Controller(make_ctx(), clock=lambda: now[0])
    assert found.status()["focus"] is None
    found.focus_session("s1")
    assert found.status()["focus"] == {"session": "s1", "seq": 1}
    found.focus_session("s2")
    assert found.status()["focus"] == {"session": "s2", "seq": 2}
    found.focus_session("../etc")                                             # not an id: ignored
    assert found.status()["focus"] == {"session": "s2", "seq": 2}
    now[0] += control.FOCUS_SECONDS + 1
    assert found.status()["focus"] is None                                    # a window opened later starts as usual


def test_the_page_says_when_its_window_is_in_front(fake):
    now = [50.0]
    server = uiserver.UiServer(fake, clock=lambda: now[0])
    server.start()
    try:
        assert server.attended() is False
        assert request(server, "GET", "/api/status")[0] == 200
        assert server.attended() is False                                     # asked, but not in front
        assert request(server, "GET", "/api/status", headers={uiserver.FRONT_HEADER: "1"})[0] == 200
        assert server.attended() is True
        now[0] += uiserver.FRONT_SECONDS + 0.1
        assert server.attended() is False                                     # it stopped saying so
        # Only our own page can say it: the header counts with the key and nothing else.
        assert request(server, "GET", "/api/status", key=False, headers={uiserver.FRONT_HEADER: "1"})[0] == 403
        assert server.attended() is False
        good = {"enabled": False}
        assert request(server, "POST", "/api/notify", body=good)[0] == 200
        assert ("set_notify", False) in fake.calls
        for bad in ({}, {"enabled": "no"}, {"enabled": 0}, {**good, "x": 1}):
            assert request(server, "POST", "/api/notify", body=bad)[0] == 400
        assert request(server, "POST", "/api/notify", body=good, origin=None)[0] == 403
    finally:
        server.stop()


@pytest.fixture
def fake():
    from test_uiserver import FakeController

    return FakeController()


def test_a_click_on_a_notice_does_what_that_notice_was_for(monkeypatch):
    opened: list[str] = []
    icon = tray.Tray(icon_path=None, tooltip=lambda: "Ahoy", menu=lambda: [], on_click=lambda: opened.append("window"),
                     log=lambda text: None)
    icon.added = True
    now = [10.0]
    monkeypatch.setattr(tray.time, "monotonic", lambda: now[0])
    assert icon.notify("Fix it needs your approval", "Tool: Bash.", on_click=lambda: opened.append("session s1"))
    icon.notice_action()()
    icon.notice_action()()                         # a second click: the notice is used up, the window opens
    assert opened == ["session s1", "window"]
    icon.notify("t", "b", on_click=lambda: opened.append("late"))
    now[0] += tray.NOTICE_CLICK_SECONDS + 1
    icon.notice_action()()                         # an old notice (the first-close notice is still on screen, say)
    icon.notify("Ahoy is still running", "…")
    icon.notice_action()()                         # a notice without an action of its own
    assert opened[2:] == ["window", "window"]
