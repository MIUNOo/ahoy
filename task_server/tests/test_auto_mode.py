"""自动批准模式。

这是整套安全设计里唯一能摘掉口头确认的开关，所以边界必须钉死：
目录白名单不放宽、死循环保护照样生效、状态跨重启保留。
"""

from __future__ import annotations

import pytest

from task_server import executor as executor_module
from task_server.executor import MAX_APPROVAL_ROUNDS, TaskExecutor
from task_server.runner import RunResult
from task_server.runtime_state import AutoMode
from task_server.store import TaskStatus, TaskStore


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


@pytest.fixture
def stub_run(monkeypatch):
    calls = []

    def _install(*results: RunResult):
        queue = list(results)

        async def fake_run_task(instruction, policy, **kwargs):
            calls.append({"policy": policy, **kwargs})
            return queue.pop(0) if len(queue) > 1 else queue[0]

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        return calls

    return _install


def _executor(store, workspace, auto, announced=None):
    async def announcer(task):
        if announced is not None:
            announced.append(task)

    return TaskExecutor(
        store,
        allowed_dirs=[workspace],
        timeout_seconds=60,
        auto_mode=auto,
        announcer=announcer,
    )


def _task(store, workspace):
    return store.create("干活", str(workspace / "demo"), "1000")


class TestPersistence:
    def test_off_by_default(self, tmp_path):
        assert AutoMode(tmp_path / "auto.txt").enabled is False

    def test_survives_a_restart(self, tmp_path):
        """用户选的是开关式而不是限时 —— 重启后必须还记得它开着，
        否则服务一重启就悄悄变回询问模式，而用户以为开着。"""
        path = tmp_path / "auto.txt"
        AutoMode(path).set(True)
        assert AutoMode(path).enabled is True

        AutoMode(path).set(False)
        assert AutoMode(path).enabled is False

    def test_toggle_flips(self, tmp_path):
        auto = AutoMode(tmp_path / "auto.txt")
        assert auto.toggle() is True
        assert auto.toggle() is False

    def test_no_state_file_is_fine(self):
        assert AutoMode().enabled is False


class TestAutoApproval:
    async def test_off_parks_the_task_for_confirmation(
        self, store, workspace, stub_run, tmp_path
    ):
        stub_run(RunResult(ok=False, needs_confirmation="需要运行 python build.py"))
        task = _task(store, workspace)
        auto = AutoMode(tmp_path / "auto.txt")

        await _executor(store, workspace, auto).run_once()
        assert store.get(task.id).status is TaskStatus.NEEDS_CONFIRM

    async def test_on_resumes_without_asking(self, store, workspace, stub_run, tmp_path):
        calls = stub_run(
            RunResult(ok=False, needs_confirmation="需要运行 python build.py"),
            RunResult(ok=True, result_text="做完了。"),
        )
        task = _task(store, workspace)
        auto = AutoMode(tmp_path / "auto.txt")
        auto.set(True)

        await _executor(store, workspace, auto).run_once()

        assert store.get(task.id).status is TaskStatus.DONE
        assert len(calls) == 2, "应该自动续跑了一轮"
        assert "Bash" in calls[1]["policy"].escalations

    async def test_loop_guard_still_applies(self, store, workspace, stub_run, tmp_path):
        """auto 模式下一个解决不了的任务会无限重跑，每轮都是一次完整的
        claude 调用 —— 死循环保护必须照样生效。"""
        calls = stub_run(RunResult(ok=False, needs_confirmation="还是要权限"))
        task = _task(store, workspace)
        auto = AutoMode(tmp_path / "auto.txt")
        auto.set(True)

        await _executor(store, workspace, auto).run_once()

        assert len(calls) <= MAX_APPROVAL_ROUNDS + 2, "重试次数没有被限制住"
        assert store.get(task.id).status is not TaskStatus.RUNNING

    async def test_directory_boundary_is_not_relaxed(
        self, store, workspace, tmp_path, stub_run
    ):
        """auto 只摘掉口头确认，不放宽目录白名单。"""
        calls = stub_run(RunResult(ok=True))
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        task = store.create("越界", str(outside), "1000")

        auto = AutoMode(tmp_path / "auto.txt")
        auto.set(True)
        await _executor(store, workspace, auto).run_once()

        assert store.get(task.id).status is TaskStatus.FAILED
        assert calls == [], "越界的任务根本不该启动 claude"

    async def test_result_is_still_announced(
        self, store, workspace, stub_run, tmp_path
    ):
        """自动批准不等于静默 —— 结果照样要回拨播报。"""
        announced = []
        stub_run(
            RunResult(ok=False, needs_confirmation="需要跑脚本"),
            RunResult(ok=True, result_text="好了。"),
        )
        _task(store, workspace)
        auto = AutoMode(tmp_path / "auto.txt")
        auto.set(True)

        await _executor(store, workspace, auto, announced).run_once()
        assert announced


class TestApproveAll:
    async def test_batch_approves_everything_waiting(
        self, store, workspace, stub_run, tmp_path
    ):
        """打开 auto 时要把堆积的一并放行 —— 用户正是被堆积卡住的。"""
        stub_run(RunResult(ok=True, result_text="好了。"))
        auto = AutoMode(tmp_path / "auto.txt")
        ex = _executor(store, workspace, auto)

        for _ in range(3):
            task = _task(store, workspace)
            store.transition(task.id, TaskStatus.RUNNING)
            store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action="要权限")

        started = await ex.approve_all()
        await ex.wait_idle()
        assert len(started) == 3

    async def test_empty_queue_is_fine(self, store, workspace, tmp_path):
        auto = AutoMode(tmp_path / "auto.txt")
        assert await _executor(store, workspace, auto).approve_all() == []
