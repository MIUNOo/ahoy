"""task-server HTTP 接口测试。

接口是按「电话里能说出口的动作」设计的，所以测试也围绕这些动作，
重点验证 spoken 字段 —— 那是要直接念给用户听的。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app, describe_active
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
def active(workspace, monkeypatch):
    """把当前项目设成测试用的工作区，走真实的校验路径。"""
    monkeypatch.setattr(
        "task_server.api.settings.allowed_dirs", str(workspace), raising=False
    )
    project = ActiveProject()
    project.set(str(workspace))
    return project


@pytest.fixture
def client(store, executor, active, monkeypatch):
    # 别让后台执行器在测试里真的去跑 claude
    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    with TestClient(create_app(store, executor, active)) as c:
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


class TestActiveProject:
    """电话那头说「补一下 README」不会说是哪个仓库的 —— 由你 cd 到哪里决定。"""

    def test_dispatch_lands_in_the_active_project(self, client, store, workspace):
        task_id = client.post("/tasks", json={"instruction": "干活"}).json()["task_id"]
        assert store.get(task_id).workdir == str(workspace.resolve())

    def test_switching_project_changes_where_new_tasks_land(
        self, client, store, workspace
    ):
        other = workspace / "sub"
        other.mkdir()

        assert client.post("/project", json={"path": str(other)}).status_code == 200
        task_id = client.post("/tasks", json={"instruction": "干活"}).json()["task_id"]
        assert store.get(task_id).workdir == str(other.resolve())

    def test_switching_does_not_widen_the_security_boundary(self, client, tmp_path):
        """换项目不等于放宽边界 —— 白名单外的目录必须被拒。"""
        outside = tmp_path / "elsewhere"
        outside.mkdir()

        response = client.post("/project", json={"path": str(outside)})
        assert response.status_code == 403

    def test_nonexistent_project_is_refused(self, client, workspace):
        assert client.post(
            "/project", json={"path": str(workspace / "nope")}
        ).status_code == 403

    def test_project_is_reported(self, client, workspace):
        body = client.get("/project").json()
        assert body["path"] == str(workspace.resolve())

    def test_health_reports_the_project(self, client, workspace):
        assert client.get("/health").json()["project"] == str(workspace.resolve())

    def test_switch_reply_is_speakable(self, client, workspace):
        other = workspace / "myapp"
        other.mkdir()
        spoken = client.post("/project", json={"path": str(other)}).json()["spoken"]
        assert "myapp" in spoken

    def test_choice_survives_a_restart(self, workspace, tmp_path, monkeypatch):
        """不持久化的话，重启就回落到 ALLOWED_DIRS 第一个 —— 通常是所有项目的
        父目录，任务会静悄悄落错地方。"""
        monkeypatch.setattr(
            "task_server.api.settings.allowed_dirs", str(workspace), raising=False
        )
        state = tmp_path / "active_project.txt"
        sub = workspace / "myapp"
        sub.mkdir()

        first = ActiveProject(state)
        first.set(str(sub))

        restarted = ActiveProject(state)
        assert restarted.path == sub.resolve()

    def test_remembered_project_is_revalidated_on_load(
        self, workspace, tmp_path, monkeypatch
    ):
        """.env 的白名单可能已经改了，上次记的目录未必还在边界内。"""
        state = tmp_path / "active_project.txt"
        outside = tmp_path / "elsewhere"
        outside.mkdir()
        state.write_text(str(outside), encoding="utf-8")

        monkeypatch.setattr(
            "task_server.api.settings.allowed_dirs", str(workspace), raising=False
        )
        assert ActiveProject(state).path is None

    def test_missing_state_file_is_fine(self, tmp_path):
        assert ActiveProject(tmp_path / "nope.txt").path is None

    def test_no_state_file_configured_is_fine(self):
        assert ActiveProject().path is None

    def test_explicit_workdir_still_overrides_the_active_project(
        self, client, store, workspace
    ):
        other = workspace / "sub2"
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

    def test_get_task_includes_the_full_plan_text(self, client, store, workspace):
        """按 7 听完整计划靠这个字段——/pending-decision 给的只是摘要。"""
        task = _make_task(store, workspace)
        store.update_fields(task.id, plan_text="第一步做这个，第二步做那个。")
        body = client.get(f"/tasks/{task.id}").json()
        assert body["plan_text"] == "第一步做这个，第二步做那个。"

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

    def test_approve_starts_the_work_and_returns_immediately(
        self, client, store, workspace, executor, monkeypatch
    ):
        """接口不能等 claude 跑完 —— 电话那头按了 1 会干等到超时。"""
        task = self._park(store, workspace)

        async def fake_approve(task_id):
            return store.transition(task_id, TaskStatus.RUNNING)

        monkeypatch.setattr(executor, "approve", fake_approve)
        body = client.post(f"/tasks/{task.id}/approve").json()

        assert body["status"] == "running"
        assert "回拨" in body["spoken"], "要告诉用户结果稍后回拨，而不是谎称已完成"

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
