# SPDX-License-Identifier: AGPL-3.0-only
"""决定下来的那一刻推一条带 ``decision`` 的 task 事件（2026-09-29）。

网关靠它当场撤回正在念的「要你批准」、接着念一句准确的确认；收场时先推 task
再推会话 idle，网关就不会先看到「空闲」、状态栏闪一下「在听你说」再念汇报。
"""

from __future__ import annotations

import asyncio

from task_server.events import EVENT_SESSION, EVENT_TASK
from task_server.store import TaskStatus

from conftest import confirm_request, wait_status


def _task(store, workdir, instruction="建个目录"):
    return store.create(instruction=instruction, workdir=workdir, caller_id="1000")


def _events(executor):
    return list(executor.bus._buffer)


def _decisions(executor, task_id):
    return [
        e.data
        for e in _events(executor)
        if e.type == EVENT_TASK and e.data["id"] == task_id and "decision" in e.data
    ]


async def _paused(executor, store, workdir, fake_agent):
    fake_agent.requests = [confirm_request()]
    task = _task(store, workdir)
    run = asyncio.create_task(executor.run_once())
    await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
    return task, run


class TestDecisionEvents:
    async def test_approve_says_so_before_the_session_flips(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        before = executor.bus.last_seq
        await executor.approve(task.id)
        await asyncio.wait_for(run, 2)

        [decided] = _decisions(executor, task.id)
        assert decided["decision"] == "allow"
        assert decided["status"] == "running"
        after = [e for e in _events(executor) if e.seq > before]
        first_task = next(i for i, e in enumerate(after) if e.type == EVENT_TASK)
        first_session = next(i for i, e in enumerate(after) if e.type == EVENT_SESSION)
        assert first_task < first_session, "决定那条 task 事件先到，会话 running 在后"

    async def test_remembered_allow_is_labelled(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.approve(task.id, remember=True)
        await asyncio.wait_for(run, 2)
        assert [d["decision"] for d in _decisions(executor, task.id)] == ["allow_always"]

    async def test_deny_is_labelled(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.deny(task.id)
        await asyncio.wait_for(run, 2)
        assert [d["decision"] for d in _decisions(executor, task.id)] == ["deny"]

    async def test_turning_auto_on_labels_every_waiting_task(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        executor.auto_mode.set(True)
        await executor.approve_all()
        await asyncio.wait_for(run, 2)
        assert [d["decision"] for d in _decisions(executor, task.id)] == ["auto"]

    async def test_interrupting_a_waiting_task_is_a_silent_decision(
        self, executor, store, workdir, fake_agent
    ):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.cancel(task.id)
        await asyncio.wait_for(run, 2)
        assert [d["decision"] for d in _decisions(executor, task.id)] == ["cancel"]


class TestSettleOrder:
    async def test_done_is_published_before_the_session_goes_idle(self, executor, store, workdir):
        task = _task(store, workdir)
        await executor.run_once()
        events = _events(executor)
        done = next(
            i for i, e in enumerate(events)
            if e.type == EVENT_TASK and e.data["status"] == "done"
        )
        idle = next(
            i for i, e in enumerate(events)
            if e.type == EVENT_SESSION and e.data["status"] == "idle"
        )
        assert done < idle
        assert events[done].data["announced"] is False, "这一轮的汇报还没念"
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_interrupted_round_says_it_is_already_settled(
        self, executor, store, workdir, fake_agent
    ):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.cancel(task.id)
        await asyncio.wait_for(run, 2)
        final = [
            e.data for e in _events(executor)
            if e.type == EVENT_TASK and e.data["id"] == task.id and e.data["status"] == "cancelled"
        ]
        assert final and final[-1]["announced"] is True, "按住打断收场的不念，网关别等它"
