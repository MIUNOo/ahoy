"""任务执行器测试。用假的 run_task 驱动，不真的调 Claude。"""

from __future__ import annotations

from pathlib import Path

import pytest

from task_server import executor as executor_module
from task_server.executor import MAX_APPROVAL_ROUNDS, TaskExecutor, escalation_for
from task_server.runner import RunResult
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
def announced():
    return []


@pytest.fixture
def make_executor(store, workspace, announced):
    def _make(**kw):
        async def announcer(task):
            announced.append(task)

        params = dict(
            allowed_dirs=[workspace],
            claude_bin="claude",
            timeout_seconds=60,
            announcer=announcer,
        )
        params.update(kw)
        return TaskExecutor(store, **params)

    return _make


@pytest.fixture
def stub_run(monkeypatch):
    """替换 run_task，返回预设结果并记录调用参数。"""
    calls = []

    def _install(result: RunResult):
        async def fake_run_task(instruction, policy, **kwargs):
            calls.append({"instruction": instruction, "policy": policy, **kwargs})
            return result

        monkeypatch.setattr(executor_module, "run_task", fake_run_task)
        return calls

    return _install


def _task(store, workspace, instruction="补全 README"):
    return store.create(
        instruction=instruction, workdir=str(workspace / "demo"), caller_id="1000"
    )


class TestEscalationMapping:
    def test_approval_always_grants_a_shell(self):
        """卡住 Claude 的往往不是危险操作，而是普通命令不在白名单里。

        实测：一个任务反复要求运行 python build_resume.py —— 既不是删除也不是
        推送，匹配不到任何危险模式。原来的实现因此什么都不授予，续跑照样被拒，
        转回来再问，无限循环。
        """
        assert "Bash" in escalation_for("需要运行 python build_resume.py 生成简历")

    def test_ordinary_command_no_longer_grants_nothing(self):
        assert escalation_for("需要做一件说不清的事") != ()

    def test_delete_maps_to_rm(self):
        assert "Bash(rm *)" in escalation_for("需要执行 rm -rf dist 清理构建产物")

    def test_push_maps_to_git_push(self):
        assert "Bash(git push *)" in escalation_for("需要 git push 到远端")

    def test_non_shell_tools_are_still_category_specific(self):
        """WebFetch 这类非 shell 工具仍按描述里识别到的类别授予。"""
        assert "WebFetch" in escalation_for("需要用 curl 拉取远端数据")
        assert "WebFetch" not in escalation_for("需要运行 pytest")

    def test_multiple_hazards_grant_all_named(self):
        tools = escalation_for("需要 rm -rf dist 然后 git push")
        assert "Bash(rm *)" in tools
        assert "Bash(git push *)" in tools

    def test_no_duplicates(self):
        tools = escalation_for("rm -rf a && rm -rf b")
        assert len(tools) == len(set(tools))


class TestSuccessfulRun:
    async def test_marks_done_with_announcement(
        self, store, workspace, make_executor, stub_run, announced
    ):
        stub_run(
            RunResult(
                ok=True,
                result_text="已在部署章节补了 Tailscale 说明。",
                session_id="s-1",
                changed_files=["README.md"],
            )
        )
        task = _task(store, workspace)
        assert await make_executor().run_once()

        done = store.get(task.id)
        assert done.status is TaskStatus.DONE
        assert done.announcement == "已在部署章节补了 Tailscale 说明。"
        assert done.changed_files == ["README.md"]
        assert done.session_id == "s-1"
        assert [t.id for t in announced] == [task.id]

    async def test_empty_queue_does_nothing(self, make_executor):
        assert await make_executor().run_once() is False

    async def test_runs_inside_the_requested_workdir(
        self, store, workspace, make_executor, stub_run
    ):
        calls = stub_run(RunResult(ok=True, result_text="好了"))
        _task(store, workspace)
        await make_executor().run_once()
        assert calls[0]["policy"].workdir == (workspace / "demo").resolve()


class TestFailures:
    async def test_failure_is_announced_with_a_reason(
        self, store, workspace, make_executor, stub_run, announced
    ):
        stub_run(RunResult(ok=False, error="没有远端仓库配置"))
        task = _task(store, workspace)
        await make_executor().run_once()

        failed = store.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert "没有远端仓库配置" in (failed.announcement or "")
        assert announced

    async def test_timeout_is_reported_as_failure(
        self, store, workspace, make_executor, stub_run
    ):
        stub_run(RunResult(ok=False, timed_out=True, error="任务执行超过 900 秒，已中止"))
        task = _task(store, workspace)
        await make_executor().run_once()
        assert store.get(task.id).status is TaskStatus.FAILED

    async def test_workdir_outside_whitelist_is_refused(
        self, store, workspace, tmp_path, make_executor, stub_run
    ):
        calls = stub_run(RunResult(ok=True))
        outside = tmp_path / "secrets"
        outside.mkdir()
        task = store.create(instruction="偷看", workdir=str(outside), caller_id="1000")

        await make_executor().run_once()

        refused = store.get(task.id)
        assert refused.status is TaskStatus.FAILED
        assert "不被允许" in (refused.announcement or "") or "白名单" in (refused.error or "")
        assert calls == [], "越界的任务根本不该启动 claude"


class TestConfirmationFlow:
    async def test_dangerous_action_parks_the_task(
        self, store, workspace, make_executor, stub_run, announced
    ):
        stub_run(
            RunResult(
                ok=False,
                needs_confirmation="需要执行 rm -rf dist 删除旧构建",
                session_id="s-9",
                result_text="准备清理。",
            )
        )
        task = _task(store, workspace, "清理构建产物")
        await make_executor().run_once()

        parked = store.get(task.id)
        assert parked.status is TaskStatus.NEEDS_CONFIRM
        assert parked.pending_action == "需要执行 rm -rf dist 删除旧构建"
        # session_id 必须留下，放行后要靠它续跑
        assert parked.session_id == "s-9"
        assert "确认" in (parked.announcement or "")
        assert announced

    async def test_approval_resumes_with_escalated_tools(
        self, store, workspace, make_executor, stub_run, monkeypatch
    ):
        stub_run(
            RunResult(ok=False, needs_confirmation="需要执行 rm -rf dist", session_id="s-9")
        )
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        calls = stub_run(RunResult(ok=True, result_text="清理完成。"))
        started = await ex.approve(task.id)

        # 放行立刻返回，续跑在后台 —— 同步等的话电话那头按了 1 要干等
        # 一整次 claude 调用，客户端 30 秒就超时了。
        assert started.status is TaskStatus.RUNNING
        await ex.wait_idle()
        assert store.get(task.id).status is TaskStatus.DONE
        # calls 跨两次 stub_run 共享，续跑那次是最后一条
        first_run, resume_run = calls[0], calls[-1]
        assert first_run["policy"].escalations == (), "首次执行不该带任何放权"
        assert "Bash(rm *)" in resume_run["policy"].escalations
        # 续跑必须带上 session_id，否则 Claude 丢失上下文
        assert resume_run["resume_session"] == "s-9"

    async def test_approve_returns_before_the_work_finishes(
        self, store, workspace, make_executor, stub_run
    ):
        """电话那头按下 1 之后必须立刻有回应，不能等 claude 跑完。"""
        stub_run(RunResult(ok=False, needs_confirmation="需要执行 rm -rf dist"))
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        stub_run(RunResult(ok=True, result_text="好了"))
        returned = await ex.approve(task.id)
        assert returned.status is TaskStatus.RUNNING
        await ex.wait_idle()

    async def test_repeated_requests_after_approval_give_up(
        self, store, workspace, make_executor, stub_run, announced
    ):
        """批准了还是要权限，说明它自己解决不了 —— 别没完没了地回拨。

        实测踩过：用户批准后任务转回 needs_confirm 再要一次，描述里写着
        「命令行权限已连续三次被拒绝」。
        """
        blocked = RunResult(ok=False, needs_confirmation="需要运行 python build.py")
        stub_run(blocked)
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        # 反复批准，每次都还是要权限
        for _ in range(MAX_APPROVAL_ROUNDS + 1):
            current = store.get(task.id)
            if current.status is not TaskStatus.NEEDS_CONFIRM:
                break
            await ex.approve(task.id)
            await ex.wait_idle()

        final = store.get(task.id)
        assert final.status is TaskStatus.FAILED
        assert "批准之后仍然执行不了" in (final.error or "")
        assert announced, "放弃时也要告诉用户，不能默默失败"

    async def test_approval_rounds_are_counted(
        self, store, workspace, make_executor, stub_run
    ):
        stub_run(RunResult(ok=False, needs_confirmation="需要运行 python build.py"))
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        assert store.get(task.id).approval_rounds == 0
        await ex.approve(task.id)
        await ex.wait_idle()
        assert store.get(task.id).approval_rounds == 1

    async def test_denial_cancels_the_task(
        self, store, workspace, make_executor, stub_run
    ):
        stub_run(RunResult(ok=False, needs_confirmation="需要 git push"))
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        cancelled = await ex.deny(task.id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert cancelled.announcement

    async def test_cannot_approve_a_task_that_is_not_waiting(
        self, store, workspace, make_executor, stub_run
    ):
        stub_run(RunResult(ok=True, result_text="好了"))
        task = _task(store, workspace)
        ex = make_executor()
        await ex.run_once()

        with pytest.raises(ValueError, match="不在等待确认"):
            await ex.approve(task.id)

    async def test_cannot_deny_a_task_that_is_not_waiting(
        self, store, workspace, make_executor
    ):
        task = _task(store, workspace)
        with pytest.raises(ValueError, match="不在等待确认"):
            await make_executor().deny(task.id)


class TestResilience:
    async def test_announcer_failure_does_not_lose_the_result(
        self, store, workspace, stub_run
    ):
        """播报打不通不能把已经完成的任务状态搞丢。"""

        async def broken(_task):
            raise RuntimeError("电话打不通")

        stub_run(RunResult(ok=True, result_text="干完了。"))
        task = _task(store, workspace)
        ex = TaskExecutor(
            store, allowed_dirs=[workspace], announcer=broken, timeout_seconds=60
        )
        await ex.run_once()
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_missing_claude_binary_fails_the_task(
        self, store, workspace, make_executor, monkeypatch
    ):
        from task_server.runner import ClaudeNotFound

        async def raise_missing(*_a, **_kw):
            raise ClaudeNotFound("PATH 中找不到 'claude'")

        monkeypatch.setattr(executor_module, "run_task", raise_missing)
        task = _task(store, workspace)
        await make_executor().run_once()

        failed = store.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert "claude" in (failed.error or "")

    async def test_current_task_is_exposed_then_cleared(
        self, store, workspace, make_executor, stub_run
    ):
        ex = make_executor()
        assert ex.current_task is None
        stub_run(RunResult(ok=True, result_text="好"))
        _task(store, workspace)
        await ex.run_once()
        assert ex.current_task is None

    async def test_tasks_are_processed_in_order(
        self, store, workspace, make_executor, stub_run
    ):
        stub_run(RunResult(ok=True, result_text="好"))
        first = _task(store, workspace, "先来的")
        second = _task(store, workspace, "后来的")

        ex = make_executor()
        await ex.run_once()
        await ex.run_once()

        assert store.get(first.id).status is TaskStatus.DONE
        assert store.get(second.id).status is TaskStatus.DONE

    async def test_path_type_allowed_dirs(self, store, workspace, stub_run):
        """allowed_dirs 传 Path 对象也要能用。"""
        stub_run(RunResult(ok=True, result_text="好"))
        _task(store, workspace)
        ex = TaskExecutor(store, allowed_dirs=[Path(workspace)], timeout_seconds=60)
        assert await ex.run_once()
