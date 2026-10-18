# SPDX-License-Identifier: AGPL-3.0-only
"""会话置顶 / 归档 / 恢复（2026-10-05，``docs/2026-10-05-会话列表.md``）。

- sessions 表多一列 ``pinned_at``，老库开库时自动补；
- ``POST/DELETE /sessions/{id}/pin``、``POST /sessions/{id}/unarchive``；
- ``DELETE /sessions/{id}?stop=true`` 先停掉会话里的活再归档；
- 每次改动都推一条会话事件，别的设备立刻跟上；
- 归档会话里的汇报不再进待播报队列（不响铃），恢复后回来。

task-server 是常驻共享服务，这里只用临时库 + 假 agent + TestClient。
"""

from __future__ import annotations

import asyncio
import sqlite3

import httpx
import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app
from task_server.events import EVENT_SESSION
from task_server.store import TaskStatus, TaskStore, session_view

from conftest import confirm_request, wait_status


def _session_events(executor) -> list[dict]:
    return [e.data for e in executor.bus._buffer if e.type == EVENT_SESSION]


class TestStore:
    def test_pin_and_unpin_persist(self, tmp_path, workdir):
        path = tmp_path / "t.db"
        store = TaskStore(path)
        session = store.create_session(workdir, "甲")
        assert store.pin_session(session.id).pinned is True
        store.close()

        reopened = TaskStore(path)
        try:
            assert reopened.get_session(session.id).pinned is True
            assert reopened.unpin_session(session.id).pinned is False
            assert reopened.get_session(session.id).pinned_at is None
        finally:
            reopened.close()

    def test_pin_twice_keeps_the_first_time(self, store, workdir):
        session = store.create_session(workdir)
        first = store.pin_session(session.id).pinned_at
        assert store.pin_session(session.id).pinned_at == first

    def test_unarchive_brings_it_back_and_keeps_the_pin(self, store, workdir):
        session = store.create_session(workdir)
        store.pin_session(session.id)
        store.archive_session(session.id)
        assert session.id not in [s.id for s in store.list_sessions()]
        restored = store.unarchive_session(session.id)
        assert restored.archived is False
        assert restored.pinned is True, "归档不清置顶，恢复回来照旧"
        assert session.id in [s.id for s in store.list_sessions()]

    def test_archive_twice_keeps_the_first_time(self, store, workdir):
        session = store.create_session(workdir)
        first = store.archive_session(session.id).archived_at
        assert store.archive_session(session.id).archived_at == first

    def test_pinning_does_not_change_the_latest_active_session(self, store, workdir):
        """「最近活跃」是派活的默认归宿，置顶不能抢走它。"""
        old = store.create_session(workdir, "旧")
        fresh = store.create_session(workdir, "新")
        store.touch_session(fresh.id)
        store.pin_session(old.id)
        assert store.latest_active_session().id == fresh.id

    def test_view_carries_pinned(self, store, workdir):
        session = store.pin_session(store.create_session(workdir).id)
        view = session_view(session)
        assert view["pinned"] is True
        assert view["pinned_at"] == session.pinned_at

    def test_archived_session_reports_do_not_ring_until_restored(self, store, workdir):
        task = store.create("活", workdir, "1000")
        store.transition(task.id, TaskStatus.RUNNING)
        store.transition(task.id, TaskStatus.DONE, announcement="做完了")
        assert [t.id for t in store.pending_announcements()] == [task.id]

        store.archive_session(task.session_id)
        assert store.pending_announcements() == []
        # 未读计数照旧在（恢复后蓝点要回来），只是 App 不把归档的算进角标
        assert store.unread_report_counts() == {task.session_id: 1}

        store.unarchive_session(task.session_id)
        assert [t.id for t in store.pending_announcements()] == [task.id]


class TestMigration:
    def test_old_sessions_table_gets_pinned_at(self, tmp_path):
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', workdir TEXT NOT NULL,
                claude_session_id TEXT, status TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL, last_active_at TEXT NOT NULL, archived_at TEXT
            );
            INSERT INTO sessions (id, title, workdir, created_at, last_active_at, archived_at)
            VALUES ('s1', '老会话', '/x', '2026-01-01', '2026-01-01', NULL),
                   ('s2', '老归档', '/x', '2026-01-01', '2026-01-01', '2026-02-01');
            """
        )
        conn.commit()
        conn.close()

        store = TaskStore(path)
        try:
            assert store.get_session("s1").pinned is False
            assert store.get_session("s2").archived is True
            assert store.pin_session("s1").pinned is True
        finally:
            store.close()
        cols = {r[1] for r in sqlite3.connect(path).execute("PRAGMA table_info(sessions)")}
        assert "pinned_at" in cols


class TestApi:
    @pytest.fixture
    def client(self, store, executor, workspace, monkeypatch):
        async def idle():
            await asyncio.Event().wait()

        monkeypatch.setattr(executor, "run_forever", idle)
        monkeypatch.setattr(
            "task_server.api.settings.allowed_dirs", str(workspace), raising=False
        )
        with TestClient(create_app(store, executor, ActiveProject())) as c:
            yield c

    def test_pin_and_unpin(self, client, executor, store, workdir):
        session = store.create_session(workdir)
        body = client.post(f"/sessions/{session.id}/pin").json()
        assert body["pinned"] is True and body["pinned_at"]
        assert client.get("/sessions").json()[0]["pinned"] is True
        # 另一台设备靠这条事件跟上
        assert _session_events(executor)[-1]["id"] == session.id
        assert _session_events(executor)[-1]["pinned"] is True

        assert client.delete(f"/sessions/{session.id}/pin").json()["pinned"] is False
        assert _session_events(executor)[-1]["pinned"] is False

    def test_archive_then_unarchive(self, client, executor, store, workdir):
        session = store.create_session(workdir)
        assert client.delete(f"/sessions/{session.id}").json()["archived"] is True
        assert _session_events(executor)[-1]["archived"] is True
        assert client.get("/sessions").json() == []
        archived = client.get("/sessions?include_archived=true").json()
        assert [s["id"] for s in archived] == [session.id]

        body = client.post(f"/sessions/{session.id}/unarchive").json()
        assert body["archived"] is False
        assert _session_events(executor)[-1]["archived"] is False
        assert [s["id"] for s in client.get("/sessions").json()] == [session.id]

    def test_unknown_session_is_404(self, client):
        assert client.post("/sessions/nope/pin").status_code == 404
        assert client.delete("/sessions/nope/pin").status_code == 404
        assert client.post("/sessions/nope/unarchive").status_code == 404

    def test_archive_with_stop_cancels_the_queued_task(self, client, store, workdir):
        session = store.create_session(workdir)
        task = store.create("活", workdir, "1000", session_id=session.id)
        assert client.delete(f"/sessions/{session.id}?stop=true").json()["archived"] is True
        assert store.get(task.id).status is TaskStatus.CANCELLED
        assert store.get(task.id).announced is True, "停下来的不回拨"

    def test_archive_without_stop_keeps_the_task(self, client, store, workdir):
        """老语义：只收起来，活照跑。"""
        session = store.create_session(workdir)
        task = store.create("活", workdir, "1000", session_id=session.id)
        client.delete(f"/sessions/{session.id}")
        assert store.get(task.id).status is TaskStatus.QUEUED

    def test_health_advertises_the_capability(self, client):
        assert "session_pin" in client.get("/health").json()["capabilities"]


class TestArchiveWaiting:
    async def test_stop_denies_the_pending_permission_then_archives(
        self, store, executor, workdir, fake_agent
    ):
        """等批准的会话：挂着的请求按拒绝收尾，红点（pending_permissions）跟着灭。"""
        fake_agent.requests = [confirm_request()]
        task = store.create("活", workdir, "1000")
        run = asyncio.create_task(executor.run_once())
        await wait_status(store, task.id, TaskStatus.NEEDS_CONFIRM)
        assert executor.pending_permission_counts() == {task.session_id: 1}

        app = create_app(store, executor, ActiveProject())
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            resp = await c.delete(f"/sessions/{task.session_id}", params={"stop": "true"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["archived"] is True
        assert body["pending_permissions"] == 0
        await asyncio.wait_for(run, 2)
        assert store.get(task.id).status is TaskStatus.CANCELLED
        assert store.pending_announcements() == []
