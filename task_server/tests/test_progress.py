# SPDX-License-Identifier: AGPL-3.0-only
"""按 3 听进度：只看一个会话（2026-10-01 第九轮）。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor
from task_server.progress import (
    PROGRESS_IDLE,
    STATE_IDLE,
    STATE_QUEUED,
    STATE_RUNNING,
    STATE_UNHEARD,
    STATE_WAITING,
    describe_session_progress,
    describe_step,
    spoken_duration,
)
from task_server.store import TaskStatus, TaskStore, TranscriptEvent

NOW = datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc)


def _ts(seconds_ago: float) -> str:
    return (NOW - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds")


def _tool(name: str, **args) -> TranscriptEvent:
    return TranscriptEvent(
        task_id="t1", seq=1, ts=_ts(1), kind="tool_use", payload={"name": name, "input": args}
    )


class TestDuration:
    @pytest.mark.parametrize(
        ("seconds", "spoken"),
        [(5, "不到一分钟"), (59, "不到一分钟"), (60, "1 分钟"), (185, "3 分钟"),
         (3600, "1 小时"), (3900, "1 小时 5 分钟")],
    )
    def test_minutes_not_seconds(self, seconds, spoken):
        assert spoken_duration(seconds) == spoken


class TestStep:
    def test_tools_become_plain_words(self):
        assert describe_step(_tool("Edit", file_path="/a/b/api.py")) == "在改文件 api.py"
        assert describe_step(_tool("Read", file_path="/a/README.md")) == "在读文件 README.md"
        assert describe_step(_tool("Write", file_path="/x/new.txt")) == "在写文件 new.txt"
        assert describe_step(_tool("Bash", command="pytest -q\nls")) == "在执行命令 pytest -q"
        assert describe_step(_tool("Grep", pattern="x")) == "在搜代码"
        assert describe_step(_tool("Mystery")) == "在用工具 Mystery"
        assert describe_step(None) == ""

    def test_a_long_command_is_cut(self):
        step = describe_step(_tool("Bash", command="echo " + "a" * 100))
        assert step.endswith("…") and len(step) < 40


class TestDescribe:
    def _task(self, store, workdir, text, status, **fields):
        task = store.create(text, workdir, "app")
        if status is not TaskStatus.QUEUED:
            store.transition(task.id, TaskStatus.RUNNING)
            if status is not TaskStatus.RUNNING:
                store.transition(task.id, status, **fields)
        return replace(store.get(task.id), started_at=_ts(200))

    def test_idle(self):
        p = describe_session_progress([], now=NOW)
        assert (p.spoken, p.state, p.task_id) == (PROGRESS_IDLE, STATE_IDLE, None)

    def test_running_says_what_how_long_and_the_last_step(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        task = self._task(store, str(tmp_path), "把 README 改成中文", TaskStatus.RUNNING)
        step = TranscriptEvent(task_id=task.id, seq=3, ts=_ts(2), kind="tool_use",
                               payload={"name": "Edit", "input": {"file_path": "/p/README.md"}})
        p = describe_session_progress([task], last_step=step, now=NOW)
        assert p.state == STATE_RUNNING and p.task_id == task.id and p.status == "running"
        assert p.spoken == "正在做：把 README 改成中文。做了3 分钟。刚才在改文件 README.md。"

    def test_waiting_beats_running_and_names_the_request(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        task = self._task(store, str(tmp_path), "清理临时文件", TaskStatus.NEEDS_CONFIRM,
                          pending_action="执行命令 rm -rf build")
        p = describe_session_progress([task], now=NOW)
        assert p.state == STATE_WAITING and p.waiting_kind == "confirm"
        assert p.spoken == "在等你批准：执行命令 rm -rf build。"

    @pytest.mark.parametrize(("status", "kind", "words"), [
        (TaskStatus.NEEDS_PLAN, "plan", "计划写好了，在等你批准。"),
        (TaskStatus.NEEDS_CHOICE, "choice", "有个问题在等你选"),
    ])
    def test_plan_and_choice_are_waiting_too(self, tmp_path, status, kind, words):
        """以前的 /status 只数 needs_confirm：计划 / 选择挂着时说「没在等你」。"""
        store = TaskStore(tmp_path / "t.db")
        task = self._task(store, str(tmp_path), "重构", status, announcement="选哪个方案？")
        p = describe_session_progress([task], now=NOW)
        assert p.state == STATE_WAITING and p.waiting_kind == kind
        assert p.spoken.startswith(words)

    def test_queued(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        task = self._task(store, str(tmp_path), "跑测试", TaskStatus.QUEUED)
        p = describe_session_progress([task], now=NOW)
        assert p.state == STATE_QUEUED and p.spoken == "你的活在排队，还没开始：跑测试。"

    def test_done_but_not_heard(self, tmp_path):
        store = TaskStore(tmp_path / "t.db")
        task = self._task(store, str(tmp_path), "建目录", TaskStatus.DONE, announcement="建好了。")
        p = describe_session_progress([task], now=NOW)
        assert p.state == STATE_UNHEARD and p.spoken == "刚做完：建目录。汇报还没听。"
        store.mark_announced(task.id)
        assert describe_session_progress([store.get(task.id)], now=NOW).state == STATE_IDLE

    def test_other_sessions_waiting_are_only_counted(self):
        p = describe_session_progress([], others_waiting=2, now=NOW)
        assert p.spoken == f"{PROGRESS_IDLE} 另外还有 2 个别的会话在等你。"


class TestEndpoint:
    @pytest.fixture
    def app(self, tmp_path, monkeypatch):
        workspace = tmp_path / "projects"
        (workspace / "a").mkdir(parents=True)
        (workspace / "b").mkdir(parents=True)
        monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
        store = TaskStore(tmp_path / "tasks.db")
        executor = TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)

        async def idle():
            import asyncio

            await asyncio.Event().wait()

        monkeypatch.setattr(executor, "run_forever", idle)
        active = ActiveProject()
        active.set(str(workspace))
        with TestClient(create_app(store, executor, active)) as client:
            yield client, store, workspace

    def test_only_the_asked_session(self, app):
        """两个会话：A 在跑，B 在等你。问 A 只说 A，B 只数一个数。"""
        client, store, workspace = app
        a = store.create("A 的活", str(workspace / "a"), "app")
        store.transition(a.id, TaskStatus.RUNNING)
        store.append_event(a.id, "tool_use", {"name": "Read", "input": {"file_path": "/x/a.py"}})
        b = store.create("B 的活", str(workspace / "b"), "app")
        store.transition(b.id, TaskStatus.RUNNING)
        store.transition(b.id, TaskStatus.NEEDS_CONFIRM, pending_action="执行命令 rm x")

        got = client.get(f"/sessions/{a.session_id}/progress").json()
        assert got["state"] == "running" and got["task_id"] == a.id
        assert "A 的活" in got["spoken"] and "B 的活" not in got["spoken"]
        assert "刚才在读文件 a.py" in got["spoken"]
        assert got["others_waiting"] == 1 and "1 个别的会话在等你" in got["spoken"]

        got_b = client.get(f"/sessions/{b.session_id}/progress").json()
        assert got_b["state"] == "waiting" and got_b["waiting_kind"] == "confirm"
        assert got_b["others_waiting"] == 0

    def test_unknown_session_is_404(self, app):
        client, _store, _ws = app
        assert client.get("/sessions/nope/progress").status_code == 404

    def test_capability_is_listed(self, app):
        client, _store, _ws = app
        assert "session_progress" in client.get("/health").json()["capabilities"]
