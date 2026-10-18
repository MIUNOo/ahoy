# SPDX-License-Identifier: AGPL-3.0-only
"""task-server HTTP 接口测试。

接口是按「电话里能说出口的动作」设计的，所以测试也围绕这些动作，
重点验证 spoken 字段 —— 那是要直接念给用户听的。
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app, describe_active
from task_server.events import Event, sse_frame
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

        async def fake_approve(task_id, *, remember=False):
            return store.transition(task_id, TaskStatus.RUNNING)

        monkeypatch.setattr(executor, "approve", fake_approve)
        body = client.post(f"/tasks/{task.id}/approve").json()

        assert body["status"] == "running"
        assert "回拨" in body["spoken"], "要告诉用户结果稍后回拨，而不是谎称已完成"

    def test_deny_ends_the_task(self, client, store, workspace, executor, monkeypatch):
        """否决 = 终止这个任务、等新指令（2026-09-29，用户定的规则）。

        M2 到这一轮之间，否决一个灰区工具只拒这一步、模型换个办法接着干——
        用户明确否掉了：「换方法应该由用户说出口」。回话就是那句确认。
        """
        task = self._park(store, workspace)

        async def fake_deny(task_id):
            store.transition(task_id, TaskStatus.CANCELLED, announcement="好，不做了，等你的新指令。")
            return store.mark_announced(task_id)

        monkeypatch.setattr(executor, "deny", fake_deny)
        body = client.post(f"/tasks/{task.id}/deny").json()
        assert body["status"] == "cancelled"
        assert body["spoken"] == "好，不做了，等你的新指令。"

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


class TestTranscript:
    """终端式 transcript 的读接口。M2 只落库 + 读，M3 才转推到 WS。"""

    def test_events_come_back_in_order(self, client, store, workspace):
        task = _make_task(store, workspace)
        store.append_event(task.id, "user_instruction", {"text": "补全 README"})
        store.append_event(task.id, "tool_use", {"name": "Read", "tool_use_id": "t1"})
        store.append_event(task.id, "result", {"is_error": False})

        body = client.get(f"/tasks/{task.id}/transcript").json()
        assert body["task_id"] == task.id
        assert [e["kind"] for e in body["events"]] == [
            "user_instruction",
            "tool_use",
            "result",
        ]
        assert [e["seq"] for e in body["events"]] == [1, 2, 3]
        assert body["events"][1]["payload"]["name"] == "Read"

    def test_after_only_returns_the_tail(self, client, store, workspace):
        """断线重连靠 seq 补齐，不用整段重传。"""
        task = _make_task(store, workspace)
        for i in range(4):
            store.append_event(task.id, "assistant_text", {"text": f"第 {i} 句"})

        body = client.get(f"/tasks/{task.id}/transcript?after=2").json()
        assert [e["seq"] for e in body["events"]] == [3, 4]

    def test_a_task_with_no_events_is_empty_not_an_error(self, client, store, workspace):
        task = _make_task(store, workspace)
        assert client.get(f"/tasks/{task.id}/transcript").json()["events"] == []

    def test_unknown_task_is_404(self, client):
        assert client.get("/tasks/nope/transcript").status_code == 404

    def test_seq_is_per_session(self, client, store, workspace):
        """seq 按**会话**递增（M3 改的；M2 时是按任务）。

        同一个会话里的第二个任务接着上一个的号往下排——会话页要把这条对话的
        所有事件连成一条流，断线时客户端只带一个 after=seq 回来补齐。
        """
        a = _make_task(store, workspace, "活 A")
        b = _make_task(store, workspace, "活 B")
        assert a.session_id == b.session_id  # 同 workdir，落进同一个会话
        store.append_event(a.id, "assistant_text", {"text": "a1"})
        store.append_event(b.id, "assistant_text", {"text": "b1"})
        assert store.list_events(b.id)[0].seq == 2
        assert [e.seq for e in store.list_session_events(a.session_id)] == [1, 2]

    def test_session_transcript_aggregates_the_whole_conversation(
        self, client, store, workspace
    ):
        a = _make_task(store, workspace, "活 A")
        b = _make_task(store, workspace, "活 B")
        store.append_event(a.id, "assistant_text", {"text": "a1"})
        store.append_event(b.id, "assistant_text", {"text": "b1"})
        body = client.get(f"/sessions/{a.session_id}/transcript").json()
        assert [e["seq"] for e in body["events"]] == [1, 2]
        assert [e["task_id"] for e in body["events"]] == [a.id, b.id]

    def test_session_transcript_after_returns_only_the_tail(
        self, client, store, workspace
    ):
        a = _make_task(store, workspace, "活 A")
        store.append_event(a.id, "assistant_text", {"text": "a1"})
        store.append_event(a.id, "assistant_text", {"text": "a2"})
        body = client.get(f"/sessions/{a.session_id}/transcript?after=1").json()
        assert [e["payload"]["text"] for e in body["events"]] == ["a2"]

    def test_session_transcript_of_an_unknown_session_is_404(self, client):
        assert client.get("/sessions/nope/transcript").status_code == 404


class TestApproveScope:
    """按 1 是"这一次"，不能悄悄变成"以后都别问我"。"""

    def _park(self, store, workspace):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM, pending_action="要跑 curl")
        return task

    def test_no_body_means_once(self, client, store, workspace, executor, monkeypatch):
        seen = {}

        async def fake_approve(task_id, *, remember=False):
            seen["remember"] = remember
            return store.transition(task_id, TaskStatus.RUNNING)

        monkeypatch.setattr(executor, "approve", fake_approve)
        task = self._park(store, workspace)
        # 网关（电话按 1）就是不带 body 的这一发
        client.post(f"/tasks/{task.id}/approve")
        assert seen["remember"] is False

    def test_session_scope_is_opt_in(self, client, store, workspace, executor, monkeypatch):
        seen = {}

        async def fake_approve(task_id, *, remember=False):
            seen["remember"] = remember
            return store.transition(task_id, TaskStatus.RUNNING)

        monkeypatch.setattr(executor, "approve", fake_approve)
        task = self._park(store, workspace)
        client.post(f"/tasks/{task.id}/approve", json={"scope": "session"})
        assert seen["remember"] is True


class TestSessionsApi:
    """会话的增删查改。App 首页那一屏全靠这几条。"""

    def test_list_starts_empty(self, client):
        assert client.get("/sessions").json() == []

    def test_create_defaults_to_the_current_project(self, client, workspace):
        body = client.post("/sessions", json={}).json()
        assert body["workdir"] == str(workspace.resolve())
        assert body["status"] == "idle"
        assert body["claude_session_id"] is None

    def test_create_refuses_a_directory_outside_the_whitelist(self, client, tmp_path):
        outside = tmp_path / "别处"
        outside.mkdir()
        # 新开会话不等于放宽边界，走的是和执行时同一套目录校验
        assert client.post("/sessions", json={"workdir": str(outside)}).status_code == 403

    def test_get_one(self, client):
        created = client.post("/sessions", json={"title": "甲"}).json()
        assert client.get(f"/sessions/{created['id']}").json()["title"] == "甲"

    def test_get_unknown_is_404(self, client):
        assert client.get("/sessions/nope").status_code == 404

    def test_rename(self, client):
        created = client.post("/sessions", json={}).json()
        renamed = client.patch(
            f"/sessions/{created['id']}", json={"title": "重构 README"}
        ).json()
        assert renamed["title"] == "重构 README"
        assert client.get(f"/sessions/{created['id']}").json()["title"] == "重构 README"

    def test_rename_unknown_is_404(self, client):
        assert client.patch("/sessions/nope", json={"title": "x"}).status_code == 404

    def test_delete_archives_instead_of_deleting(self, client):
        created = client.post("/sessions", json={}).json()
        assert client.delete(f"/sessions/{created['id']}").json()["archived"] is True
        assert client.get("/sessions").json() == []
        # 归档不是删除：直接问它还在
        assert client.get(f"/sessions/{created['id']}").status_code == 200
        assert len(client.get("/sessions?include_archived=true").json()) == 1

    def test_delete_unknown_is_404(self, client):
        assert client.delete("/sessions/nope").status_code == 404

    def test_the_list_carries_the_two_red_dot_counters(self, client, store, workspace):
        """列表页红点的原料要跟着 /sessions 一起回来（M5）。

        App 拿到列表就该能画红点，不能再为每个会话各问一次——那是 N+1 次
        往返，而列表页是 App 打开后看到的第一屏。
        """
        created = client.post("/sessions", json={}).json()
        assert created["pending_permissions"] == 0
        assert created["unread_reports"] == 0

        task = store.create(
            instruction="补全 README",
            workdir=str(workspace),
            caller_id="1000",
            session_id=created["id"],
        )
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")

        row = next(s for s in client.get("/sessions").json() if s["id"] == created["id"])
        assert row["unread_reports"] == 1


class TestDispatchLandsInASession:
    """派活必须有归属。电话入口不会说"哪个会话"，服务端得替它决定。"""

    def test_without_a_session_it_lands_in_the_latest_active_one(self, client):
        first = client.post("/sessions", json={"title": "甲"}).json()
        second = client.post("/sessions", json={"title": "乙"}).json()
        # 最近建的那个就是最近活跃的
        body = client.post("/tasks", json={"instruction": "补全 README"}).json()
        assert body["session_id"] == second["id"]
        assert body["session_id"] != first["id"]

    def test_without_any_session_one_is_created(self, client, workspace):
        body = client.post("/tasks", json={"instruction": "补全 README"}).json()
        assert body["session_id"]
        sessions = client.get("/sessions").json()
        assert [s["id"] for s in sessions] == [body["session_id"]]
        # 首条指令给会话起了名
        assert sessions[0]["title"] == "补全 README"
        assert sessions[0]["workdir"] == str(workspace.resolve())

    def test_an_explicit_session_wins(self, client):
        target = client.post("/sessions", json={"title": "甲"}).json()
        client.post("/sessions", json={"title": "乙"})  # 更近，但没被指定
        body = client.post(
            "/tasks", json={"instruction": "干活", "session_id": target["id"]}
        ).json()
        assert body["session_id"] == target["id"]

    def test_an_unknown_session_is_404(self, client):
        response = client.post(
            "/tasks", json={"instruction": "干活", "session_id": "nope"}
        )
        assert response.status_code == 404

    def test_the_task_view_carries_the_session(self, client):
        body = client.post("/tasks", json={"instruction": "干活"}).json()
        assert client.get(f"/tasks/{body['task_id']}").json()["session_id"] == body["session_id"]


class TestSseFrame:
    """SSE 的线上格式。

    这里只测「一条事件长什么样」，不起 HTTP 流：``/events`` 是一条**故意不
    结束**的响应，用 TestClient 的同步 portal 或 httpx 的 ASGI transport 去读
    都会在收尾时挂死（两种都实测过）。端到端那一步用 `curl -N` 验真流，
    消费侧的解析由网关的 `test_taskclient_events` 覆盖。
    """

    def test_carries_id_type_and_json(self):
        frame = sse_frame(Event(seq=7, type="transcript", data={"text": "改完了"}))
        assert frame.startswith(b"id: 7\nevent: transcript\ndata: ")
        assert frame.endswith(b"\n\n")
        assert "改完了" in frame.decode("utf-8")

    def test_json_stays_on_one_line(self):
        """SSE 靠换行分帧，data 里混进真换行就是把一条事件劈成两半。"""
        frame = sse_frame(Event(seq=1, type="transcript", data={"text": "第一行\n第二行"}))
        assert frame.decode("utf-8").count("\n") == 4  # id / event / data / 空行


class TestHealthSaysWhatThisProcessCanDo:
    """常驻进程是不是旧代码（2026-09-28 晚：task-server 三天没重启，打断一路 404）。"""

    def test_capabilities_include_cancel(self, client):
        body = client.get("/health").json()
        assert "cancel" in body["capabilities"]
        assert "claim_preempt" in body["capabilities"]
        assert body["started_at"] > 0
        assert body["uptime_seconds"] >= 0

    def test_the_busy_fields_the_console_reads_are_still_there(self, client):
        body = client.get("/health").json()
        assert "active" in body and "running_sessions" in body


class TestClaimPreempt:
    def test_preempt_takes_over_someone_elses_lease(self, client, store, workspace):
        task = _make_task(store, workspace)
        url = f"/announcements/{task.id}/claim"
        assert client.post(url, json={"owner": "sip"}).json()["granted"] is True
        assert client.post(url, json={"owner": "app"}).json()["granted"] is False
        taken = client.post(url, json={"owner": "app", "preempt": True}).json()
        assert taken == {"granted": True, "owner": "app"}
        assert client.post(url, json={"owner": "sip"}).json()["granted"] is False


class TestAnnouncedOnlySettlesTheRoundThatWasRead:
    def test_a_status_that_moved_on_is_not_settled(self, client, store, workspace):
        """念「要你批准」的途中任务被批掉、跑完了：done 的汇报不能被一并吞掉。"""
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.NEEDS_CONFIRM)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="做完了。")
        response = client.post(f"/tasks/{task.id}/announced", params={"status": "needs_confirm"})
        assert response.status_code == 200
        assert store.get(task.id).announced is False
        assert [t.id for t in store.pending_announcements()] == [task.id]

    def test_the_matching_status_is_settled(self, client, store, workspace):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="做完了。")
        client.post(f"/tasks/{task.id}/announced", params={"status": "done"})
        assert store.get(task.id).announced is True

    def test_without_status_it_settles_as_before(self, client, store, workspace):
        task = _make_task(store, workspace)
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="做完了。")
        client.post(f"/tasks/{task.id}/announced")
        assert store.get(task.id).announced is True


class TestReportsSeenEndpoint:
    """``POST /sessions/{id}/reports/seen``（2026-10-05）：App 显示过的汇报记成已读。"""

    def test_marks_what_is_on_screen(self, client, store, workspace):
        session = client.post("/sessions", json={}).json()
        task = store.create(
            instruction="补全 README",
            workdir=str(workspace),
            caller_id="1000",
            session_id=session["id"],
        )
        store.transition(task.id, TaskStatus.RUNNING)
        seq = store.append_event(task.id, "assistant_text", {"text": "补好了"}).seq
        store.transition(task.id, TaskStatus.DONE, announcement="干完了")

        reply = client.post(f"/sessions/{session['id']}/reports/seen", json={"upto_seq": seq})
        assert reply.status_code == 200
        assert reply.json() == {"marked": [task.id]}
        row = next(s for s in client.get("/sessions").json() if s["id"] == session["id"])
        assert row["unread_reports"] == 0
        assert client.get("/announcements").json() == []

    def test_unknown_session_is_404(self, client):
        reply = client.post("/sessions/nope/reports/seen", json={"upto_seq": 3})
        assert reply.status_code == 404

    def test_capability_is_advertised(self, client):
        assert "reports_seen" in client.get("/health").json()["capabilities"]
