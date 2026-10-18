# SPDX-License-Identifier: AGPL-3.0-only
"""用户拒绝 = 终止这个任务、回到等新指令（2026-09-29）。

用户原话：「命令被拒绝的时候怎么可以让他想个办法自己干呢，应该是被用户拒绝是
终止这个命令执行，等待新的指令，如果要换个方法应该由用户说出口」。

规则：**拒绝即终止，换方法由用户开口**。

- 拒绝（confirm）和否决计划（plan）给模型的都是 ``interrupt=True``，拒绝理由写清
  「终止了、别换办法、等新指令」；
- 任务**当场**落 cancelled 并销账：不回拨、不念「做完了」；
- 会话当场回 idle（网关念完确认直接「在听」，不经过「在干活」）；
- 会话可续：下一条指令 resume 同一段对话，前面垫一句「上一条被拒绝终止了」；
- 模型拿到拒绝还想接着调工具：直接挡掉，不再问人；
- 等批准超时：同一套收场。
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from task_server import executor as executor_module
from task_server.events import EVENT_PERMISSION_REQUEST, EVENT_SESSION, EVENT_TASK
from task_server.executor import (
    DENIED_PREFACE,
    DENY_ANNOUNCEMENT,
    DENY_CONFIRM_MESSAGE,
    DENY_PLAN_MESSAGE,
    DENY_TIMEOUT_MESSAGE,
    TIMEOUT_ANNOUNCEMENT,
    TIMEOUT_PREFACE,
    TaskExecutor,
)
from task_server.runner import Decision, RunResult
from task_server.runtime_state import AutoMode, PlanMode
from task_server.store import SessionStatus, TaskStatus

from conftest import confirm_request, plan_request, wait_status


def _task(store, workdir, instruction="建个目录", session_id=None):
    return store.create(
        instruction=instruction, workdir=workdir, caller_id="1000", session_id=session_id
    )


def _events(executor, after=0):
    return [e for e in executor.bus._buffer if e.seq > after]


async def _paused(executor, store, workdir, fake_agent, request=None, status=TaskStatus.NEEDS_CONFIRM):
    fake_agent.requests = [request or confirm_request()]
    task = _task(store, workdir)
    run = asyncio.create_task(executor.run_once())
    await wait_status(store, task.id, status)
    return task, run


class TestTheModelIsStopped:
    async def test_deny_interrupts_the_turn(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.deny(task.id)
        await asyncio.wait_for(run, 2)

        [decision] = fake_agent.decisions
        assert decision.allow is False
        assert decision.interrupt is True, "拒绝要掐掉这一轮，不让模型换个办法接着干"
        assert decision.message == DENY_CONFIRM_MESSAGE
        # runner 那边也叫停了（client.interrupt()），和按住打断同一个开关
        assert fake_agent.cancels[0] is not None and fake_agent.cancels[0].is_set()

    def test_the_message_for_the_model_says_stop_and_wait(self):
        for message in (DENY_CONFIRM_MESSAGE, DENY_PLAN_MESSAGE, DENY_TIMEOUT_MESSAGE):
            assert "终止" in message
            assert "新指令" in message
        assert "拒绝" in DENY_CONFIRM_MESSAGE
        assert "不要尝试其他方法" in DENY_CONFIRM_MESSAGE

    async def test_a_model_that_keeps_going_is_blocked_without_asking(
        self, executor, store, workdir, fake_agent, monkeypatch
    ):
        """模型读到拒绝还想调下一个工具（SDK 没停住）：当场拒绝 + interrupt，不再挂起问人。"""
        seen: list[Decision] = []

        async def stubborn(instruction, policy, *, decide, cancel=None, on_event=None, **_):
            first = await decide(confirm_request("执行命令 rm -rf build"))
            seen.append(first)
            # 无视 interrupt，换条路接着干
            second = await asyncio.wait_for(decide(confirm_request("执行命令 git clean -fdx")), 1)
            seen.append(second)
            return RunResult(ok=False, interrupted=True, session_id="fake-session")

        monkeypatch.setattr(executor_module, "run_task", stubborn)
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        before = executor.bus.last_seq
        await executor.deny(task.id)
        await asyncio.wait_for(run, 2)

        assert [d.allow for d in seen] == [False, False]
        assert seen[1].interrupt is True
        assert seen[1].message == DENY_CONFIRM_MESSAGE
        later = _events(executor, before)
        assert not any(e.type == EVENT_PERMISSION_REQUEST for e in later), "不许再冒出一条要你批准"
        assert not any(
            e.type == EVENT_TASK and e.data["status"] in ("needs_confirm", "running") for e in later
        )
        assert store.get(task.id).status is TaskStatus.CANCELLED


class TestTheTaskEnds:
    async def test_lands_cancelled_on_the_spot_and_is_settled(
        self, executor, store, workdir, fake_agent
    ):
        task, run = await _paused(executor, store, workdir, fake_agent)
        returned = await executor.deny(task.id)
        # 当场就是终态，不等 runner 收尾
        assert returned.status is TaskStatus.CANCELLED
        assert returned.announced is True, "不回拨、不进汇报队列"
        assert returned.announcement == DENY_ANNOUNCEMENT
        await asyncio.wait_for(run, 2)
        final = store.get(task.id)
        assert final.status is TaskStatus.CANCELLED
        assert final.announced is True
        assert store.pending_announcements() == []

    async def test_no_callback(self, store, workspace, workdir, fake_agent, monkeypatch):
        seen = []

        async def announce(task):
            seen.append(task.status)

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        ex = TaskExecutor(
            store, allowed_dirs=[Path(workspace)], timeout_seconds=60, announcer=announce,
            auto_mode=AutoMode(), plan_mode=PlanMode(), permission_timeout=5,
        )
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await ex.deny(task.id)
        await asyncio.wait_for(run, 2)
        assert seen == [TaskStatus.NEEDS_CONFIRM], f"只有那条请求回拨过，拒绝之后不回拨：{seen}"

    async def test_decision_event_then_idle_and_never_running_again(
        self, executor, store, workdir, fake_agent
    ):
        task, run = await _paused(executor, store, workdir, fake_agent)
        before = executor.bus.last_seq
        await executor.deny(task.id)
        await asyncio.wait_for(run, 2)

        later = _events(executor, before)
        first = later[0]
        assert first.type == EVENT_TASK
        assert first.data["decision"] == "deny"
        assert first.data["status"] == "cancelled"
        assert first.data["announced"] is True
        sessions = [e.data["status"] for e in later if e.type == EVENT_SESSION]
        assert sessions and sessions[0] == "idle", f"拒绝后会话直接空闲：{sessions}"
        assert "running" not in sessions, f"不许翻回「在干活」：{sessions}"
        assert store.get_session(task.session_id).status is SessionStatus.IDLE


class TestTheSessionCarriesOn:
    async def test_next_instruction_resumes_and_is_told(self, executor, store, workdir, fake_agent):
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.deny(task.id)
        await asyncio.wait_for(run, 2)
        session_id = store.get(task.id).session_id
        assert store.get_session(session_id).claude_session_id == "fake-session"

        fake_agent.requests = []
        second = _task(store, workdir, "那就先列一下目录", session_id=session_id)
        await executor.run_once()
        assert store.get(second.id).status is TaskStatus.DONE
        assert fake_agent.calls[-1]["resume_session"] == "fake-session"
        assert fake_agent.prefaces[-1] == DENIED_PREFACE
        # 垫话只垫一次
        third = _task(store, workdir, "再看看 README", session_id=session_id)
        await executor.run_once()
        assert fake_agent.prefaces[-1] is None

    async def test_new_instruction_sent_right_after_deny_waits_its_turn(
        self, executor, store, workdir, fake_agent
    ):
        """拒绝后会话马上显示空闲、用户马上派新活：新活等上一轮收完尾才起，resume 得上。"""
        task, run = await _paused(executor, store, workdir, fake_agent)
        await executor.deny(task.id)
        second = _task(store, workdir, "换成只读看看", session_id=task.session_id)
        fake_agent.requests = []
        await asyncio.wait_for(run, 2)
        await executor.run_once()
        assert store.get(second.id).status is TaskStatus.DONE
        assert fake_agent.calls[-1]["resume_session"] == "fake-session"


class TestPlanVeto:
    async def test_plan_veto_is_handled_the_same(self, executor, store, workdir, fake_agent):
        executor.plan_mode.set(True)
        task, run = await _paused(
            executor, store, workdir, fake_agent, plan_request(), TaskStatus.NEEDS_PLAN
        )
        before = executor.bus.last_seq
        returned = await executor.deny(task.id)
        await asyncio.wait_for(run, 2)

        [decision] = fake_agent.decisions
        assert decision.interrupt is True
        assert decision.message == DENY_PLAN_MESSAGE
        assert returned.status is TaskStatus.CANCELLED
        assert returned.announcement == DENY_ANNOUNCEMENT
        final = store.get(task.id)
        assert final.status is TaskStatus.CANCELLED and final.announced is True
        sessions = [e.data["status"] for e in _events(executor, before) if e.type == EVENT_SESSION]
        assert "running" not in sessions and sessions[-1] == "idle"


class TestTimeoutIsConsistent:
    async def test_timeout_ends_the_same_way(self, store, workspace, workdir, fake_agent, monkeypatch):
        seen = []

        async def announce(task):
            seen.append(task.status)

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        ex = TaskExecutor(
            store, allowed_dirs=[Path(workspace)], timeout_seconds=60, announcer=announce,
            auto_mode=AutoMode(), plan_mode=PlanMode(), permission_timeout=0.05,
        )
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        await ex.run_once()

        [decision] = fake_agent.decisions
        assert decision.interrupt is True and decision.message == DENY_TIMEOUT_MESSAGE
        final = store.get(task.id)
        assert final.status is TaskStatus.CANCELLED
        assert final.announced is True
        assert final.announcement == TIMEOUT_ANNOUNCEMENT
        assert seen == [TaskStatus.NEEDS_CONFIRM], "人不在，超时不回拨"
        assert store.get_session(task.session_id).status is SessionStatus.IDLE
        sessions = [e.data["status"] for e in ex.bus._buffer if e.type == EVENT_SESSION]
        assert sessions[-1] == "idle"
        assert "running" not in sessions[sessions.index("waiting"):]

        fake_agent.requests = []
        _task(store, workdir, "接着来", session_id=task.session_id)
        await ex.run_once()
        assert fake_agent.prefaces[-1] == TIMEOUT_PREFACE
        assert fake_agent.calls[-1]["resume_session"] == "fake-session"


class TestAutoModeUntouched:
    async def test_auto_mode_never_denies(self, executor, store, workdir, fake_agent):
        executor.auto_mode.set(True)
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        await executor.run_once()
        assert [d.allow for d in fake_agent.decisions] == [True]
        assert store.get(task.id).status is TaskStatus.DONE
