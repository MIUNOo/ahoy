# SPDX-License-Identifier: AGPL-3.0-only
"""本机窗口答权限请求：``POST /console/permissions/{request_id}``（2026-12-12）。

Windows 启动器的会话页在电脑上点 [允许] / [拒绝] 走这一条。它和手机那条
``POST /permissions/{request_id}`` 答的是同一个 Future，区别只在入口要本机口令。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from task_server.api import CAPABILITIES, ActiveProject, create_app
from task_server.executor import TaskExecutor, _Pending
from task_server.runner import ToolRequest
from task_server.store import TaskStatus, TaskStore

TOKEN = "console-token-for-tests-0123456789abcdef"
CONSOLE = {"X-Console-Token": TOKEN}


@pytest.fixture
def env(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    store = TaskStore(tmp_path / "tasks.db")
    executor = TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    events: list = []
    publish = executor.bus.publish

    def spy(type_, data):
        events.append((type_, data))
        return publish(type_, data)

    monkeypatch.setattr(executor.bus, "publish", spy)
    app = create_app(store, executor, ActiveProject(), console_token=TOKEN)
    with TestClient(app, client=("127.0.0.1", 50000)) as client:
        client.store, client.executor, client.events, client.app = store, executor, events, app
        yield client


def _waiting(env, request_id: str, command: str = "rm -rf build"):
    """一个停在「要你批准」上的任务，挂着一条请求。"""
    task = env.store.create("清一下构建目录", "/nowhere", "1000")
    env.store.transition(task.id, TaskStatus.RUNNING)
    env.store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action=f"执行命令 {command}")
    loop = asyncio.new_event_loop()
    try:
        future = loop.create_future()
    finally:
        loop.close()
    pending = _Pending(
        request_id=request_id, task_id=task.id, session_id=task.session_id,
        request=ToolRequest(kind="confirm", tool_name="Bash", tool_use_id="toolu_1",
                            description=f"执行命令 {command}", input={"command": command}),
        future=future,
    )
    env.executor._pending[task.id] = pending
    env.executor._by_request[request_id] = pending
    return task.id, future


def test_capability_is_announced():
    assert "console_permissions" in CAPABILITIES


def test_allow_resolves_the_same_future_and_tells_every_device(env):
    task_id, future = _waiting(env, "req-a")
    r = env.post("/console/permissions/req-a", json={"decision": "allow"}, headers=CONSOLE)
    assert r.status_code == 200, r.text
    assert r.json()["task_id"] == task_id and r.json()["status"] == "running"
    assert future.result().allow is True and future.result().remember is False
    # 手机靠这条带 decision 的 task 事件当场跟上。
    assert any(kind == "task" and data.get("decision") == "allow" and data["id"] == task_id
               for kind, data in env.events)


def test_deny_ends_the_task(env):
    task_id, future = _waiting(env, "req-b")
    r = env.post("/console/permissions/req-b", json={"decision": "deny"}, headers=CONSOLE)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert future.result().allow is False and future.result().interrupt is True


def test_needs_the_console_token(env):
    _, future = _waiting(env, "req-c")
    for headers in ({}, {"X-Console-Token": "wrong"}, {"X-Console-Token": TOKEN[:-1]}):
        r = env.post("/console/permissions/req-c", json={"decision": "allow"}, headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "console_only"
    assert not future.done()


def test_refuses_browsers_and_proxies_even_with_the_token(env):
    _, future = _waiting(env, "req-d")
    for extra in ({"Origin": "http://127.0.0.1:8091"}, {"Sec-Fetch-Site": "same-origin"},
                  {"X-Forwarded-For": "192.168.1.20"}):
        r = env.post("/console/permissions/req-d", json={"decision": "allow"}, headers={**CONSOLE, **extra})
        assert r.status_code == 403
    assert not future.done()


def test_refuses_another_machine_even_with_the_token(env):
    _, future = _waiting(env, "req-e")
    far = TestClient(env.app, client=("192.168.1.20", 50000))  # 不进 with：不重跑启动 / 收尾
    r = far.post("/console/permissions/req-e", json={"decision": "allow"}, headers=CONSOLE)
    assert r.status_code == 403
    assert not future.done()


def test_a_request_answered_on_the_phone_is_a_409_not_the_next_one(env):
    """手机先答了；本机再点同一条：409，而且**不会**落到同一会话后来的另一条请求上。"""
    _waiting(env, "req-old")
    assert env.post("/permissions/req-old", json={"decision": "allow"}).status_code == 200
    env.executor._by_request.pop("req-old", None)  # 真实流程里等待的那一头醒来后会清掉它
    _, newer = _waiting(env, "req-new", command="git push --force")
    r = env.post("/console/permissions/req-old", json={"decision": "allow"}, headers=CONSOLE)
    assert r.status_code == 409
    assert not newer.done()


def test_unknown_request_is_a_409(env):
    r = env.post("/console/permissions/nope", json={"decision": "deny"}, headers=CONSOLE)
    assert r.status_code == 409


@pytest.mark.parametrize("decision", ["allow_always", "", "yes", None])
def test_only_allow_and_deny(env, decision):
    _, future = _waiting(env, "req-f")
    r = env.post("/console/permissions/req-f", json={"decision": decision}, headers=CONSOLE)
    assert r.status_code == 422
    assert not future.done()
