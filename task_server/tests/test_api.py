"""task-server HTTP 接口测试。

接口是按「电话里能说出口的动作」设计的，所以测试也围绕这些动作，
重点验证 spoken 字段 —— 那是要直接念给用户听的。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from task_server.api import create_app, describe_active
from task_server.executor import TaskExecutor
from task_server.store import Task, TaskStatus, TaskStore


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    return root


@pytest.fixture
def store(tmp_path):
    s = TaskStore(tmp_path / "tasks.db")
    yield s


@pytest.fixture
def executor(store, workspace):
    return TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)


@pytest.fixture
def client(store, executor, workspace, monkeypatch):
    # 别让后台执行器在测试里真的去跑 claude
    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    monkeypatch.setattr(
        "task_server.api.default_workdir", lambda: str(workspace)
    )
    with TestClient(create_app(store, executor)) as c:
        yield c


def _make_task(store, workspace, instruction="补全 README") -> Task:
    return store.create(
        instruction=instruction, workdir=str(workspace), caller_id="1000"
    )


class TestDescribeActive:
    def test_nothing_running(self):
        assert describe_active([]) == "现在没有在跑的任务。"

    def test_mentions_the_running_one_by_name(self, store, workspace):
        task = _make_task(store, workspace, "补全部署文档")
        store.transition(task.id, TaskStatus.RUNNING)
        spoken = describe_active(store.list_active())
        assert "补全部署文档" in spoken

    def test_counts_the_queue(self, store, workspace):
        for i in range(3):
            _make_task(store, workspace, f"活 {i}")
        assert "3 个排队" in describe_active(store.list_active())

    def test_mentions_pending_confirmations(self, store, workspace):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action="rm -rf")
        assert "确认" in describe_active(store.list_active())


class TestCreate:
    def test_派活_returns_a_speakable_confirmation(self, client):
        response = client.post(
            "/tasks", json={"instruction": "把 README 补全", "caller_id": "1000"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["task_id"]
        assert body["status"] == "queued"
        assert "回拨" in body["spoken"]

    def test_empty_instruction_is_rejected(self, client):
        assert client.post("/tasks", json={"instruction": ""}).status_code == 422

    def test_task_is_persisted(self, client, store):
        task_id = client.post("/tasks", json={"instruction": "干活"}).json()["task_id"]
        assert store.get(task_id).instruction == "干活"

    def test_explicit_workdir_is_honoured(self, client, store, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        task_id = client.post(
            "/tasks", json={"instruction": "干活", "workdir": str(other)}
        ).json()["task_id"]
        assert store.get(task_id).workdir == str(other)


class TestQueries:
    def test_health_reports_active_count(self, client, store, workspace):
        _make_task(store, workspace)
        body = client.get("/health").json()
        assert body["ok"] is True
        assert body["active"] == 1

    def test_status_is_speakable(self, client, store, workspace):
        task = _make_task(store, workspace, "跑测试")
        store.transition(task.id, TaskStatus.RUNNING)
        assert "跑测试" in client.get("/status").json()["spoken"]

    def test_get_task_by_id(self, client, store, workspace):
        task = _make_task(store, workspace)
        body = client.get(f"/tasks/{task.id}").json()
        assert body["id"] == task.id
        assert body["status"] == "queued"

    def test_unknown_task_is_404(self, client):
        assert client.get("/tasks/nope").status_code == 404

    def test_list_returns_recent_tasks(self, client, store, workspace):
        _make_task(store, workspace, "第一件")
        _make_task(store, workspace, "第二件")
        assert len(client.get("/tasks").json()) == 2


class TestConfirmation:
    def _park(self, store, workspace) -> Task:
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        return store.transition(
            task.id, TaskStatus.NEEDS_CONFIRM, pending_action="需要 rm -rf dist"
        )

    def test_approve_runs_the_task(self, client, store, workspace, executor, monkeypatch):
        task = self._park(store, workspace)

        async def fake_approve(task_id):
            return store.transition(
                task_id, TaskStatus.RUNNING
            ) and store.transition(task_id, TaskStatus.DONE, announcement="清理完成。")

        monkeypatch.setattr(executor, "approve", fake_approve)
        body = client.post(f"/tasks/{task.id}/approve").json()
        assert body["spoken"] == "清理完成。"
        assert body["status"] == "done"

    def test_deny_cancels(self, client, store, workspace):
        task = self._park(store, workspace)
        body = client.post(f"/tasks/{task.id}/deny").json()
        assert body["status"] == "cancelled"
        assert body["spoken"]

    def test_approving_a_task_that_is_not_waiting_is_409(
        self, client, store, workspace
    ):
        task = _make_task(store, workspace)
        assert client.post(f"/tasks/{task.id}/approve").status_code == 409

    def test_confirming_an_unknown_task_is_404(self, client):
        assert client.post("/tasks/nope/approve").status_code == 404
        assert client.post("/tasks/nope/deny").status_code == 404


class TestAnnouncements:
    def test_pending_announcements_lists_finished_tasks(
        self, client, store, workspace
    ):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="干完了。")

        pending = client.get("/announcements").json()
        assert [t["id"] for t in pending] == [task.id]
        assert pending[0]["announcement"] == "干完了。"

    def test_marking_announced_removes_it_from_pending(
        self, client, store, workspace
    ):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="好了")

        client.post(f"/tasks/{task.id}/announced")
        assert client.get("/announcements").json() == []

    def test_queued_tasks_are_not_announceable(self, client, store, workspace):
        _make_task(store, workspace)
        assert client.get("/announcements").json() == []
