# SPDX-License-Identifier: AGPL-3.0-only
"""任务执行器测试。用假 agent 驱动，不真的调 Claude。

主线只有一条，而且是 M2 的全部理由：**用户按下的那个键，到达了模型**。
所以几乎每个测试都有两条断言——任务状态对了，以及 ``fake_agent.decisions``
里真的收到了对应的 Decision。只断言状态的话，"按钮点了但没送到"这种缺陷
一条都测不出来（那正是 M2 之前的真实处境）。
"""

from __future__ import annotations

import asyncio

import pytest

from task_server.executor import (
    AUTO_CHOICE_MESSAGE,
    DENY_ANNOUNCEMENT,
    DENY_CONFIRM_MESSAGE,
    DENY_TIMEOUT_MESSAGE,
    TaskExecutor,
)
from task_server.runner import RunResult
from task_server.store import TaskStatus

from conftest import choice_request, confirm_request, plan_request, wait_status


def _task(store, workdir, instruction="补全 README"):
    return store.create(instruction=instruction, workdir=workdir, caller_id="1000")


class TestHappyPath:
    async def test_runs_and_finishes(self, executor, store, workdir, fake_agent):
        task = _task(store, workdir)
        assert await executor.run_once() is True
        done = store.get(task.id)
        assert done.status is TaskStatus.DONE
        assert done.announcement
        assert fake_agent.runs == 1

    async def test_empty_queue(self, executor):
        assert await executor.run_once() is False

    async def test_records_the_claude_session_id(self, executor, store, workdir):
        """claude 那边的会话 ID 记两处：任务上（这一轮跑在哪条对话上）和
        会话上（这条对话现在的 ID，下一轮 resume 用它）。"""
        task = _task(store, workdir)
        await executor.run_once()
        done = store.get(task.id)
        assert done.claude_session_id == "fake-session"
        assert store.get_session(done.session_id).claude_session_id == "fake-session"

    async def test_resumes_the_session_next_round(self, executor, store, workdir, fake_agent):
        """同一会话的第二个活是这条 claude 对话的下一轮 —— M3 的核心。

        「刚才那个文件再改一下」能对上，全靠这一行 resume。
        """
        first = _task(store, workdir)
        await executor.run_once()
        second = _task(store, workdir, "接着上一轮改")
        await executor.run_once()
        assert store.get(first.id).session_id == store.get(second.id).session_id
        assert fake_agent.calls[-1]["resume_session"] == "fake-session"

    async def test_first_round_of_a_fresh_session_does_not_resume(
        self, executor, store, workdir, fake_agent
    ):
        session = store.create_session(workdir)
        store.create(instruction="头一轮", workdir=workdir, caller_id="1000",
                     session_id=session.id)
        await executor.run_once()
        assert fake_agent.calls[-1]["resume_session"] is None

    async def test_failure_lands_failed_with_reason(self, executor, store, workdir, fake_agent):
        fake_agent.result = RunResult(ok=False, error="claude 崩了")
        task = _task(store, workdir)
        await executor.run_once()
        failed = store.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert "claude 崩了" in (failed.error or "")
        assert failed.announcement

    async def test_workdir_outside_whitelist_is_refused(self, executor, store, tmp_path):
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        task = _task(store, str(outside))
        await executor.run_once()
        assert store.get(task.id).status is TaskStatus.FAILED


class TestConfirmButton:
    """灰区工具 → needs_confirm → 按 1 → 同一次调用继续。"""

    async def test_approve_reaches_the_model(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        waiting = await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        assert waiting.pending_action == "执行命令 curl https://example.com"
        assert "curl" in (waiting.announcement or "")

        await executor.approve(task.id)
        await run

        # 决定真的送到了模型手上
        assert [d.allow for d in fake_agent.decisions] == [True]
        assert store.get(task.id).status is TaskStatus.DONE
        # 同一个进程从阻塞点继续：全程只跑了一次，没有"批准后再起一轮 resume"
        assert fake_agent.runs == 1

    async def test_deny_ends_the_task(self, executor, store, workdir, fake_agent):
        """否决一个灰区工具 = 终止这个任务（2026-09-29：拒绝即终止，换方法由用户开口）。

        以前这里是「模型改口继续收尾」，用户明确否掉了。细节见 test_deny_stops.py。
        """
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        reply = await executor.deny(task.id)
        assert reply.announcement == DENY_ANNOUNCEMENT
        await run

        decision = fake_agent.decisions[0]
        assert decision.allow is False
        assert decision.interrupt is True
        assert decision.message == DENY_CONFIRM_MESSAGE
        assert store.get(task.id).status is TaskStatus.CANCELLED

    async def test_always_allow_echoes_the_rule_back(
        self, executor, store, workdir, fake_agent
    ):
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.approve(task.id, remember=True)
        await run
        assert fake_agent.decisions[0].remember is True

    async def test_two_permission_points_in_one_run(
        self, executor, store, workdir, fake_agent
    ):
        """一轮里可以停很多次，每次都是同一个进程。"""
        fake_agent.requests = [confirm_request("执行命令 rm x"), confirm_request("执行命令 git push")]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.approve(task.id)
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.approve(task.id)
        await run

        assert len(fake_agent.decisions) == 2
        assert fake_agent.runs == 1

    async def test_approve_without_pending_is_rejected(self, executor, store, workdir):
        task = _task(store, workdir)
        with pytest.raises(ValueError):
            await executor.approve(task.id)

    async def test_double_approve_is_rejected(self, executor, store, workdir, fake_agent):
        """连按两次 1 不该把下一个权限点也悄悄批掉。"""
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.approve(task.id)
        with pytest.raises(ValueError):
            await executor.approve(task.id)
        await run

    async def test_timeout_denies_and_interrupts(self, store, workspace, workdir, monkeypatch, fake_agent):
        """30 分钟没人应答就 deny 掉这一轮，不能让进程永远挂着。"""
        from task_server import executor as executor_module

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        ex = TaskExecutor(
            store, allowed_dirs=[workspace], timeout_seconds=60, permission_timeout=0.05
        )
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        await ex.run_once()

        decision = fake_agent.decisions[0]
        assert decision.allow is False
        assert decision.interrupt is True
        assert decision.message == DENY_TIMEOUT_MESSAGE
        assert store.get(task.id).status is TaskStatus.CANCELLED


class TestChoiceButtons:
    async def test_choose_sends_the_label_back(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [choice_request(options=("Python", "Go", "Rust"))]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        waiting = await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        assert waiting.choice_options == ["Python", "Go", "Rust"]
        assert waiting.announcement == "用哪种语言？"

        await executor.choose(task.id, 2)
        await run

        assert fake_agent.decisions[0].answer == "Go"
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_dropped_options_are_spoken(self, executor, store, workdir, fake_agent):
        """超出按键上限被截掉的选项必须念出来，静默丢弃会让用户以为没听懂。"""
        fake_agent.requests = [choice_request(dropped=2)]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        waiting = await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        assert "2 个选项" in (waiting.announcement or "")
        await executor.choose(task.id, 1)
        await run

    async def test_out_of_range_index(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [choice_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        with pytest.raises(ValueError):
            await executor.choose(task.id, 9)
        await executor.choose(task.id, 1)
        await run

    async def test_deny_is_not_applicable_to_choice(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [choice_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        with pytest.raises(ValueError):
            await executor.deny(task.id)
        await executor.choose(task.id, 1)
        await run


class TestPlanButtons:
    async def test_plan_mode_is_passed_through(self, executor, store, workdir, fake_agent):
        executor.plan_mode.set(True)
        _task(store, workdir)
        await executor.run_once()
        assert fake_agent.calls[-1]["plan_mode"] is True

    async def test_approve_plan_continues_in_place(self, executor, store, workdir, fake_agent):
        executor.plan_mode.set(True)
        fake_agent.requests = [plan_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        waiting = await wait_status(store, task.id, TaskStatus.NEEDS_PLAN)
        assert waiting.plan_text == "先读 README，再补一节安装步骤。"
        assert waiting.announcement

        await executor.approve(task.id)
        await run
        assert fake_agent.decisions[0].allow is True
        assert store.get(task.id).status is TaskStatus.DONE
        assert fake_agent.runs == 1

    async def test_deny_plan_interrupts_the_turn(self, executor, store, workdir, fake_agent):
        """否决整份计划：这一轮到此为止（和拒绝一个工具一样，2026-09-29）。"""
        executor.plan_mode.set(True)
        fake_agent.requests = [plan_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())

        await wait_status(store, task.id, TaskStatus.NEEDS_PLAN)
        reply = await executor.deny(task.id)
        assert reply.announcement == DENY_ANNOUNCEMENT
        await run

        assert fake_agent.decisions[0].interrupt is True
        assert store.get(task.id).status is TaskStatus.CANCELLED


class TestAnnouncer:
    async def test_announces_pause_and_finish(self, store, workspace, workdir, monkeypatch, fake_agent):
        from task_server import executor as executor_module

        seen = []

        async def announce(task):
            seen.append((task.id, task.status))

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        ex = TaskExecutor(
            store, allowed_dirs=[workspace], timeout_seconds=60, announcer=announce
        )
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await ex.approve(task.id)
        await run

        statuses = [s for _, s in seen]
        assert TaskStatus.NEEDS_CONFIRM in statuses
        assert TaskStatus.DONE in statuses

    async def test_announcer_failure_does_not_break_the_task(
        self, store, workspace, workdir, monkeypatch, fake_agent
    ):
        from task_server import executor as executor_module

        async def boom(task):
            raise RuntimeError("电话打不通")

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        ex = TaskExecutor(
            store, allowed_dirs=[workspace], timeout_seconds=60, announcer=boom
        )
        task = _task(store, workdir)
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.DONE


class TestShutdown:
    async def test_shutdown_releases_pending(self, executor, store, workdir, fake_agent):
        """进程要退出时，挂着的请求得被掐掉，否则 run_task 永远悬着。"""
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.shutdown()
        await asyncio.wait_for(run, timeout=2)
        assert fake_agent.decisions[0].interrupt is True


class TestTranscript:
    async def test_events_are_appended(self, executor, store, workdir, fake_agent):
        fake_agent.requests = [confirm_request()]
        task = _task(store, workdir)
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await executor.approve(task.id)
        await run

        events = store.list_events(task.id)
        kinds = [e.kind for e in events]
        assert kinds[0] == "user_instruction"
        assert "permission_request" in kinds
        assert "permission_decision" in kinds
        assert kinds[-1] == "result"
        # seq 严格递增，断线补齐靠它
        assert [e.seq for e in events] == list(range(1, len(events) + 1))

    async def test_after_returns_only_the_tail(self, executor, store, workdir):
        task = _task(store, workdir)
        await executor.run_once()
        all_events = store.list_events(task.id)
        tail = store.list_events(task.id, after=all_events[0].seq)
        assert len(tail) == len(all_events) - 1
        assert tail[0].seq == all_events[1].seq


class TestAutoChoiceMessage:
    async def test_auto_never_picks_for_the_user(self, executor, store, workdir, fake_agent):
        """auto 模式撞上岔路口不代选，而是把"没人可问"这个事实告诉模型。"""
        executor.auto_mode.set(True)
        fake_agent.requests = [choice_request()]
        _task(store, workdir)
        await executor.run_once()
        decision = fake_agent.decisions[0]
        assert decision.allow is False
        assert decision.answer is None
        assert decision.message == AUTO_CHOICE_MESSAGE


class TestModelWiring:
    """task_model 得从 TaskExecutor 一路传到 run_task，不能半路丢在 kwargs 里。

    真正钉不钉得住模型（盖过 resume 会话原本的模型）在 runner 层测，这里只
    管"配的那个值真的到了 run_task 手上"。
    """

    async def test_configured_model_reaches_run_task(self, store, workspace, fake_agent, monkeypatch):
        from pathlib import Path

        from task_server import executor as executor_module
        from task_server.runtime_state import AutoMode, PlanMode

        async def fake_run_task(instruction, policy, **kwargs):
            return await fake_agent.run(instruction, policy, **kwargs)

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)

        ex = TaskExecutor(
            store,
            allowed_dirs=[Path(workspace)],
            claude_bin="claude",
            task_model="opus",
            timeout_seconds=60,
            auto_mode=AutoMode(),
            plan_mode=PlanMode(),
        )
        _task(store, str(workspace / "demo"))
        await ex.run_once()
        assert fake_agent.calls[0]["task_model"] == "opus"

    async def test_default_model_is_opus(self, executor, store, workdir, fake_agent):
        """不专门配置时，TaskExecutor 自己的默认值也是 opus——跟 Settings 默认值对齐。"""
        _task(store, workdir)
        await executor.run_once()
        assert fake_agent.calls[0]["task_model"] == "opus"


class TestExecutorPassesImages:
    """跟着这句话发出去的图片交给 run_task（2026-11-01）；没图时不传这个参数。"""

    async def test_task_images_reach_run_task(self, executor, store, workdir, fake_agent):
        session = store.create_session(str(workdir))
        store.add_pending_image(session.id, "img1", 4, 3, 10)
        task = store.create("看图", str(workdir), "app", session_id=session.id)
        store.attach_pending_images(session.id, task.id)
        await executor.run_once()
        await asyncio.sleep(0.05)
        [images] = fake_agent.images
        assert [i.id for i in images] == ["img1"]

    async def test_no_images_no_parameter(self, executor, store, workdir, fake_agent):
        store.create("不带图", str(workdir), "app")
        await executor.run_once()
        await asyncio.sleep(0.05)
        assert fake_agent.images == [None]
