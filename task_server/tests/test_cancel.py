# SPDX-License-Identifier: AGPL-3.0-only
"""用户按住说话打断 agent（2026-09-28）。

规则（``docs/2026-09-28-持续通话与花费门控.md`` 段 B）：

- 在跑的任务：交给 runner 的 ``cancel`` 被置位（runner 用 ``client.interrupt()``
  让模型停在当前这一步），落 **cancelled**；
- 在等批准的任务：挂着的权限请求判为拒绝（带 interrupt）并从挂着的列表里清掉；
- 排队中的任务：直接取消；
- 一律**不回拨**（announced），会话保持可继续：session_id 记在会话上，下一条
  指令 resume 同一段对话，并垫一句「上一条被打断了」给模型。

task-server 是常驻共享服务，这里只用假 agent + TestClient，不碰真任务。
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app
from task_server.executor import CANCEL_MESSAGE, INTERRUPTED_PREFACE
from task_server.store import TaskStatus

from conftest import confirm_request, wait_status


def _task(store, workdir, instruction="写个脚本", session_id=None):
    return store.create(
        instruction=instruction, workdir=workdir, caller_id="1000", session_id=session_id
    )


class TestCancelRunning:
    async def test_running_task_is_interrupted_not_killed(self, executor, store, workdir, fake_agent):
        fake_agent.work = asyncio.Event()
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.RUNNING)
        await asyncio.sleep(0.01)

        returned = await executor.cancel(task.id)
        assert returned.status is TaskStatus.RUNNING, "收场是异步的，返回时还在收"
        await asyncio.wait_for(run, 2)

        # runner 拿到的就是这个 Event，而且被置位了——停下靠的是 interrupt，
        # 不是把 run_task 的协程硬 cancel 掉
        assert fake_agent.cancels[0] is not None and fake_agent.cancels[0].is_set()
        done = store.get(task.id)
        assert done.status is TaskStatus.CANCELLED
        assert done.announced is True, "不回拨"
        assert store.pending_announcements() == []

    async def test_session_stays_resumable_and_the_model_is_told(
        self, executor, store, workdir, fake_agent
    ):
        fake_agent.work = asyncio.Event()
        first = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, first.id, TaskStatus.RUNNING)
        await asyncio.sleep(0.01)
        await executor.cancel(first.id)
        await asyncio.wait_for(run, 2)

        session_id = store.get(first.id).session_id
        assert store.get_session(session_id).claude_session_id == "fake-session"

        fake_agent.work = None
        second = _task(store, workdir, "改成用 Go 写", session_id=session_id)
        await executor.run_once()
        assert store.get(second.id).status is TaskStatus.DONE
        assert store.get(second.id).session_id == session_id
        assert fake_agent.calls[-1]["resume_session"] == "fake-session"
        assert fake_agent.prefaces[-1] == INTERRUPTED_PREFACE
        # 垫话只垫一次
        third = _task(store, workdir, "再加个测试", session_id=session_id)
        await executor.run_once()
        assert store.get(third.id).status is TaskStatus.DONE
        assert fake_agent.prefaces[-1] is None


class TestCancelWaiting:
    async def test_pending_permission_is_denied_and_cleared(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        assert len(executor.pending_requests) == 1

        await executor.cancel(task.id)
        assert executor.pending_requests == [], "挂着的请求当场清掉，App 上的红点跟着灭"
        await asyncio.wait_for(run, 2)

        decision = fake_agent.decisions[0]
        assert decision.allow is False and decision.interrupt is True
        assert decision.message == CANCEL_MESSAGE
        done = store.get(task.id)
        assert done.status is TaskStatus.CANCELLED
        assert done.announced is True
        assert executor.pending_permission_counts() == {}


class TestCancelOther:
    async def test_queued_task_is_cancelled_on_the_spot(self, executor, store, workdir, fake_agent):
        task = _task(store, workdir)
        cancelled = await executor.cancel(task.id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert cancelled.announced is True
        assert await executor.run_once() is False
        assert fake_agent.runs == 0

    async def test_finished_task_cannot_be_cancelled(self, executor, store, workdir):
        task = _task(store, workdir)
        await executor.run_once()
        with pytest.raises(ValueError):
            await executor.cancel(task.id)

    async def test_cancel_session_stops_what_is_running(self, executor, store, workdir, fake_agent):
        fake_agent.work = asyncio.Event()
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.RUNNING)
        await asyncio.sleep(0.01)
        stopped = await executor.cancel_session(store.get(task.id).session_id)
        assert [t.id for t in stopped] == [task.id]
        await asyncio.wait_for(run, 2)
        assert store.get(task.id).status is TaskStatus.CANCELLED

    async def test_cancel_session_with_nothing_running(self, executor, store, workdir):
        session = store.create_session(workdir)
        assert await executor.cancel_session(session.id) == []


class TestCancelApi:
    @pytest.fixture
    def client(self, store, executor, workspace, monkeypatch):
        async def idle():
            await asyncio.Event().wait()

        monkeypatch.setattr(executor, "run_forever", idle)
        monkeypatch.setattr(
            "task_server.api.settings.allowed_dirs", str(workspace), raising=False
        )
        active = ActiveProject()
        with TestClient(create_app(store, executor, active)) as c:
            yield c

    def test_cancel_queued_task(self, client, store, workdir):
        task = _task(store, workdir)
        resp = client.post(f"/tasks/{task.id}/cancel")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "cancelled"
        assert body["spoken"] == "好的，停下了。"
        assert store.get(task.id).announced is True

    def test_cancel_finished_task_is_a_conflict(self, client, store, workdir):
        task = _task(store, workdir)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE)
        assert client.post(f"/tasks/{task.id}/cancel").status_code == 409

    def test_cancel_unknown_task(self, client):
        assert client.post("/tasks/nope/cancel").status_code == 404

    def test_cancel_session_with_nothing_to_stop(self, client, store, workdir):
        session = store.create_session(workdir)
        resp = client.post(f"/sessions/{session.id}/cancel")
        assert resp.status_code == 200
        assert resp.json()["task_id"] is None

    def test_cancel_session_stops_the_queued_one(self, client, store, workdir):
        session = store.create_session(workdir)
        task = _task(store, workdir, session_id=session.id)
        resp = client.post(f"/sessions/{session.id}/cancel")
        assert resp.status_code == 200
        assert resp.json()["task_id"] == task.id
        assert store.get(task.id).status is TaskStatus.CANCELLED
