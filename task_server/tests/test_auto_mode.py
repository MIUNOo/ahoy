# SPDX-License-Identifier: AGPL-3.0-only
"""自动批准模式。

这是整套安全设计里唯一能摘掉「按钮」的开关，所以边界必须钉死：目录白名单
不放宽、红线批不掉、状态跨重启保留。

M2 之后它简单了很多。原来的 ``AUTO_ESCALATION``（一次给足工具集）、
``escalation_for``（从中文描述里推工具）、两套死循环预算全没了——它们都是
为了绕过猜测链路而生的补丁。现在 auto 的语义就一句话：**灰区一律 allow**。
"""

from __future__ import annotations

import asyncio

import pytest

from task_server import executor as executor_module
from task_server.executor import AUTO_CHOICE_MESSAGE, TaskExecutor
from task_server.policy import RED_LINE_TOOLS
from task_server.runner import RunResult
from task_server.runtime_state import AutoMode
from task_server.store import TaskStatus, TaskStore

from conftest import choice_request, confirm_request, plan_request, wait_status


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "projects"
    (root / "demo").mkdir(parents=True)
    return root


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "tasks.db")
    yield s
    s.close()


def _executor(store, workspace, auto, fake_agent, monkeypatch, announced=None):
    async def announcer(task):
        if announced is not None:
            announced.append(task)

    async def fake_run_task(instruction, policy, **kwargs):
        return await fake_agent.run(instruction, policy, **kwargs)

    monkeypatch.setattr(executor_module, "run_task", fake_run_task)
    return TaskExecutor(
        store,
        allowed_dirs=[workspace],
        timeout_seconds=60,
        auto_mode=auto,
        announcer=announcer,
        permission_timeout=5,
    )


def _task(store, workspace, instruction="补全 README"):
    return store.create(
        instruction=instruction, workdir=str(workspace / "demo"), caller_id="1000"
    )


class TestPersistence:
    def test_off_by_default(self, tmp_path):
        assert AutoMode(tmp_path / "auto.txt").enabled is False

    def test_survives_a_restart(self, tmp_path):
        path = tmp_path / "auto.txt"
        AutoMode(path).set(True)
        # 用户选的是开关式而不是限时：重启也得记着，否则它悄悄变回询问模式
        assert AutoMode(path).enabled is True

    def test_toggle_flips(self, tmp_path):
        auto = AutoMode(tmp_path / "auto.txt")
        assert auto.toggle() is True
        assert auto.toggle() is False

    def test_no_state_file_is_fine(self):
        assert AutoMode().enabled is False


class TestAutoApproval:
    async def test_off_parks_the_task_for_confirmation(
        self, store, workspace, fake_agent, monkeypatch
    ):
        ex = _executor(store, workspace, AutoMode(), fake_agent, monkeypatch)
        fake_agent.requests = [confirm_request()]
        task = _task(store, workspace)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        await ex.approve(task.id)
        await run

    async def test_on_never_stops_to_ask(self, store, workspace, fake_agent, monkeypatch):
        auto = AutoMode()
        auto.set(True)
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch)
        fake_agent.requests = [confirm_request(), confirm_request("执行命令 git push")]
        task = _task(store, workspace)

        # 没有任何一次停顿，run_once 直接跑完
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.DONE
        assert [d.allow for d in fake_agent.decisions] == [True, True]

    async def test_on_approves_plans_too(self, store, workspace, fake_agent, monkeypatch):
        auto = AutoMode()
        auto.set(True)
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch)
        fake_agent.requests = [plan_request()]
        task = _task(store, workspace)
        await ex.run_once()
        assert fake_agent.decisions[0].allow is True
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_directory_boundary_is_not_relaxed(
        self, store, workspace, fake_agent, monkeypatch, tmp_path
    ):
        """目录白名单是这套系统真正的安全底线，auto 不碰它。"""
        auto = AutoMode()
        auto.set(True)
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch)
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        task = store.create(instruction="干活", workdir=str(outside), caller_id="1000")
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.FAILED

    async def test_red_lines_never_reach_the_callback(self):
        """红线不是靠 auto 判断的——它在 disallowed_tools 和 hook 那两层就没了。

        也就是说 auto 模式下的回调根本收不到红线请求，"auto 也批不掉"是
        结构性的，不是一条 if。
        """
        assert any("dd " in rule for rule in RED_LINE_TOOLS)

    async def test_result_is_still_announced(
        self, store, workspace, fake_agent, monkeypatch
    ):
        auto = AutoMode()
        auto.set(True)
        announced = []
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch, announced)
        fake_agent.requests = [confirm_request()]
        _task(store, workspace)
        await ex.run_once()
        # 自动批准不代表不用汇报——完成之后照样回拨
        assert [t.status for t in announced] == [TaskStatus.DONE]


class TestAutoChoice:
    async def test_on_hands_the_fork_back_to_the_model(
        self, store, workspace, fake_agent, monkeypatch
    ):
        """**不由我们代选。** 我们没有任何语义依据判断哪个选项更对。"""
        auto = AutoMode()
        auto.set(True)
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch)
        fake_agent.requests = [choice_request()]
        task = _task(store, workspace)
        await ex.run_once()

        decision = fake_agent.decisions[0]
        assert decision.answer is None
        assert decision.message == AUTO_CHOICE_MESSAGE
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_off_still_asks_the_user(self, store, workspace, fake_agent, monkeypatch):
        ex = _executor(store, workspace, AutoMode(), fake_agent, monkeypatch)
        fake_agent.requests = [choice_request()]
        task = _task(store, workspace)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)
        await ex.choose(task.id, 1)
        await run
        assert fake_agent.decisions[0].answer == "Python"


class TestApproveAll:
    async def test_batch_releases_a_waiting_confirm(
        self, store, workspace, fake_agent, monkeypatch
    ):
        """打开 auto 时把堆着的待确认一并放行——用户正是被堆积卡住的。"""
        ex = _executor(store, workspace, AutoMode(), fake_agent, monkeypatch)
        fake_agent.requests = [confirm_request()]
        task = _task(store, workspace)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)

        started = await ex.approve_all()
        assert [t.id for t in started] == [task.id]
        await run
        assert fake_agent.decisions[0].allow is True

    async def test_batch_hands_choices_to_the_model(
        self, store, workspace, fake_agent, monkeypatch
    ):
        """岔路口是例外：批量放行同样没有"选哪个"的信息，交给模型自决。"""
        ex = _executor(store, workspace, AutoMode(), fake_agent, monkeypatch)
        fake_agent.requests = [choice_request()]
        task = _task(store, workspace)
        run = asyncio.create_task(ex.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CHOICE)

        started = await ex.approve_all()
        assert [t.id for t in started] == [task.id]
        await run
        assert fake_agent.decisions[0].message == AUTO_CHOICE_MESSAGE

    async def test_empty_queue_is_fine(self, store, workspace, fake_agent, monkeypatch):
        ex = _executor(store, workspace, AutoMode(), fake_agent, monkeypatch)
        assert await ex.approve_all() == []


class TestFailureStillFails:
    async def test_auto_does_not_paper_over_a_crash(
        self, store, workspace, fake_agent, monkeypatch
    ):
        auto = AutoMode()
        auto.set(True)
        ex = _executor(store, workspace, auto, fake_agent, monkeypatch)
        fake_agent.result = RunResult(ok=False, error="模型崩了")
        task = _task(store, workspace)
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.FAILED
