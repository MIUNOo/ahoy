# SPDX-License-Identifier: AGPL-3.0-only
"""The window's sessions against the real task server (``task_server.api``), over a real socket.

The other tests use a stand-in. These make sure that the launcher and the real service agree: the
shapes of ``/sessions``, ``/permissions`` and the transcript, the console door
(``POST /console/permissions/{id}``) that an Allow from this computer goes through, and the 409 of a
request that somebody else answered first.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest
import uvicorn

from ahoy_launcher import sessions
from conftest import free_port, wait_until
from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor, _Pending
from task_server.runner import ToolRequest
from task_server.store import TaskStatus, TaskStore

TOKEN = "console-token-of-this-test-0123456789abcdef"
COMMAND = "Remove-Item -Recurse -Force .\\build\nWrite-Host 'done'"


@pytest.fixture
def real(tmp_path, monkeypatch):
    workspace = tmp_path / "work" / "acme-web"
    workspace.mkdir(parents=True)
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    store = TaskStore(tmp_path / "data" / "tasks.db")
    executor = TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    events: list = []
    publish = executor.bus.publish
    monkeypatch.setattr(executor.bus, "publish", lambda kind, data: (events.append((kind, data)), publish(kind, data))[1])
    project = ActiveProject()
    project.set(str(workspace))
    token_file = tmp_path / "data" / "console_token"
    token_file.write_text(TOKEN, encoding="utf-8")
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(create_app(store, executor, project, console_token=TOKEN),
                                           host="127.0.0.1", port=port, log_level="critical", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    assert wait_until(lambda: server.started, 30)

    class Real:
        pass

    found = Real()
    found.store, found.executor, found.events, found.port, found.token_file = store, executor, events, port, token_file
    found.workspace = workspace
    found.api = sessions.TaskApi(port, token_file)
    later = iter(range(0, 10_000_000, 10))
    found.said = []
    found.window = sessions.Sessions(lambda: found.api, log=found.said.append, clock=lambda: float(next(later)))

    def waiting(request_id: str, command: str = COMMAND) -> tuple[str, asyncio.Future]:
        """A task of a new session that stops at "needs your approval" with one request."""
        session = store.create_session(str(workspace), "Clean the build folder")
        task = store.create("Clean the build folder", str(workspace), "1000", session_id=session.id)
        store.append_event(task.id, "user_instruction", {"text": "Clean the build folder"})
        store.append_event(task.id, "tool_use", {"name": "PowerShell", "tool_use_id": "u1", "input": {"command": command}})
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action=f"run the command {command}")
        loop = asyncio.new_event_loop()
        try:
            future = loop.create_future()
        finally:
            loop.close()
        pending = _Pending(request_id=request_id, task_id=task.id, session_id=session.id, future=future,
                           request=ToolRequest(kind="confirm", tool_name="PowerShell", tool_use_id="u1",
                                               description=f"run the command {command}", input={"command": command}))
        executor._pending[task.id] = pending
        executor._by_request[request_id] = pending
        return session.id, future

    found.waiting = waiting
    yield found
    server.should_exit = True
    thread.join(20)


def test_a_waiting_session_is_listed_first_and_opens_with_the_whole_command(real):
    idle = real.store.create_session(str(real.workspace), "An idle one")
    session_id, _ = real.waiting("reqreal00001")
    listed = real.window.list()
    assert listed["ok"] is True and listed["waiting"] == 1
    assert [row["id"] for row in listed["sessions"]] == [session_id, idle.id]
    first = listed["sessions"][0]
    assert first["state"] == "waiting" and first["title"] == "Clean the build folder"
    assert first["folder"] == str(real.workspace) and first["agent"].startswith("Claude")
    assert listed["sessions"][1]["state"] == "idle"
    detail = real.window.detail(session_id, 0)
    assert [line["kind"] for line in detail["lines"]] == ["user", "tool"]
    assert detail["lines"][1]["name"] == "PowerShell"
    request = detail["requests"][0]
    assert request["id"] == "reqreal00001" and request["tool"] == "PowerShell" and request["complete"] is True
    assert request["fields"] == [{"name": "command", "value": COMMAND}]
    assert real.window.detail(idle.id, 0)["requests"] == []          # the other session does not see it


def test_allow_reaches_the_real_task_server_through_the_console_door(real):
    session_id, future = real.waiting("reqreal00002")
    real.window.detail(session_id, 0)
    assert real.window.decide(session_id, "reqreal00002", "allow") == {"result": "allowed"}
    assert future.result().allow is True and future.result().remember is False
    # The phone learns it from the same events as for an answer given on the phone.
    assert any(kind == "task" and data.get("decision") == "allow" for kind, data in real.events)
    # A second click on the same button: nothing to answer any more.
    assert real.window.decide(session_id, "reqreal00002", "allow") == {"result": "refused"}
    assert TOKEN not in json.dumps(real.said)


def test_deny_ends_the_task(real):
    session_id, future = real.waiting("reqreal00003")
    real.window.detail(session_id, 0)
    assert real.window.decide(session_id, "reqreal00003", "deny") == {"result": "denied"}
    assert future.result().allow is False and future.result().interrupt is True


def test_answered_on_the_phone_first_then_clicked_here(real, monkeypatch):
    """Both orders of the race, against the real service."""
    import urllib.request

    def phone(request_id: str) -> None:   # what the gateway does for the phone
        urllib.request.urlopen(urllib.request.Request(
            f"http://127.0.0.1:{real.port}/permissions/{request_id}", data=b'{"decision": "deny"}',
            headers={"Content-Type": "application/json"}, method="POST"), timeout=10).close()

    session_id, future = real.waiting("reqreal00004")
    real.window.detail(session_id, 0)
    phone("reqreal00004")
    assert future.result().allow is False
    assert real.window.decide(session_id, "reqreal00004", "allow") == {"result": "stale"}

    # The phone answers between the launcher's look and its own answer: the task server refuses (409).
    session_id, future = real.waiting("reqreal00005")
    real.window.detail(session_id, 0)
    decide = sessions.TaskApi.decide

    def late(self, request_id, decision):
        phone(request_id)
        return decide(self, request_id, decision)

    monkeypatch.setattr(sessions.TaskApi, "decide", late)
    assert real.window.decide(session_id, "reqreal00005", "allow") == {"result": "stale"}
    assert future.result().allow is False


def test_the_real_task_server_refuses_the_console_door_without_the_token(real):
    session_id, future = real.waiting("reqreal00006")
    real.window.detail(session_id, 0)
    real.token_file.write_text("another-installs-token-" + "0" * 30, encoding="utf-8")
    assert real.window.decide(session_id, "reqreal00006", "allow") == {"result": "failed"}
    assert not future.done()
    real.token_file.write_text(TOKEN, encoding="utf-8")
    assert real.window.decide(session_id, "reqreal00006", "allow") == {"result": "allowed"}


# ── Stop, against the real service ────────────────────


def test_stop_reaches_the_real_task_server_and_the_phone_sees_it(real):
    """A session that waits for approval: Stop ends the waiting request (denied, with interrupt, the
    way "hold to interrupt" does on the phone) and every device gets the event."""
    session_id, future = real.waiting("reqreal00010")
    real.window.list()
    assert real.window.stop(session_id) == {"result": "stopped"}
    assert future.result().allow is False and future.result().interrupt is True
    assert any(kind == "task" and data.get("decision") == "cancel" for kind, data in real.events)
    assert real.executor.pending_requests == []
    assert TOKEN not in json.dumps(real.said)


def test_stop_of_a_queued_task_and_of_a_session_with_nothing_to_stop(real):
    session = real.store.create_session(str(real.workspace), "Queued work")
    task = real.store.create("Run the tests", str(real.workspace), "1000", session_id=session.id)
    quiet = real.store.create_session(str(real.workspace), "Nothing going on")
    real.window.list()
    assert real.window.stop(session.id) == {"result": "stopped"}
    assert real.store.get(task.id).status is TaskStatus.CANCELLED
    assert any(kind == "session" and data["id"] == session.id for kind, data in real.events)
    assert real.window.stop(session.id) == {"result": "stale"}            # already stopped
    assert real.window.stop(quiet.id) == {"result": "stale"}              # never ran


def test_the_real_task_server_refuses_a_stop_without_the_token(real):
    session = real.store.create_session(str(real.workspace), "Queued work")
    task = real.store.create("Run the tests", str(real.workspace), "1000", session_id=session.id)
    real.window.list()
    real.token_file.write_text("another-installs-token-" + "0" * 30, encoding="utf-8")
    assert real.window.stop(session.id) == {"result": "failed"}
    assert real.store.get(task.id).status is TaskStatus.QUEUED
    real.token_file.write_text(TOKEN, encoding="utf-8")
    assert real.window.stop(session.id) == {"result": "stopped"}
