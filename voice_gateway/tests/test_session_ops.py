# SPDX-License-Identifier: AGPL-3.0-only
"""会话置顶 / 归档 / 恢复在网关这一侧（2026-10-05）。

- App 发 ``session_pin`` / ``session_unpin`` / ``session_archive {stop?}`` /
  ``session_unarchive``，网关转给 task-server，回一帧 ``session_op``；
- 失败回 ``session_op {ok: false, message}``，**不发通用 error 帧**（那条会变成红横幅）；
- 会话列表快照带上已归档的（已归档页要看得到），每行带 ``pinned``。
"""

from __future__ import annotations

import dataclasses

import httpx

from voice_gateway import ws_server
from voice_gateway.taskclient import AgentSession, TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection

from test_taskclient import _client as _http_client
from test_ws_server import FakeServerConn, FakeTasks


class OpsTasks(FakeTasks):
    def __init__(self, sessions=None, *, fail: TaskServerError | None = None) -> None:
        super().__init__(sessions)
        self.ops: list[tuple] = []
        self.fail = fail

    def _find(self, session_id):
        for s in self.sessions:
            if s.id == session_id:
                return s
        raise TaskServerError("404", status_code=404)

    def _replace(self, session_id, **changes):
        if self.fail is not None:
            raise self.fail
        old = self._find(session_id)
        new = dataclasses.replace(old, **changes)
        self.sessions[self.sessions.index(old)] = new
        return new

    async def pin_agent_session(self, session_id):
        self.ops.append(("pin", session_id))
        return self._replace(session_id, pinned=True)

    async def unpin_agent_session(self, session_id):
        self.ops.append(("unpin", session_id))
        return self._replace(session_id, pinned=False)

    async def archive_agent_session(self, session_id, *, stop=False):
        self.ops.append(("archive", session_id, stop))
        return self._replace(session_id, archived=True)

    async def unarchive_agent_session(self, session_id):
        self.ops.append(("unarchive", session_id))
        return self._replace(session_id, archived=False)


def _session(id_="s1", **kw) -> AgentSession:
    return AgentSession(id=id_, title="甲", workdir="/proj", status="idle", **kw)


def _app(tasks) -> tuple[FakeServerConn, AppClient]:
    fake = FakeServerConn()
    return fake, AppClient(WsConnection(fake), tasks)


class TestFramesAreRegistered:
    def test_control_types(self):
        for kind in ("session_pin", "session_unpin", "session_archive", "session_unarchive"):
            assert kind in ws_server.CONTROL_TYPES

    def test_protocol_table_lists_them(self):
        doc = ws_server.__doc__
        for name in ("session_pin", "session_unpin", "session_archive", "session_unarchive", "session_op"):
            assert name in doc


class TestSessionOps:
    async def test_pin_then_unpin(self):
        tasks = OpsTasks([_session()])
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_pin", "session_id": "s1"})
        await client.handle_control({"type": "session_unpin", "session_id": "s1"})
        assert tasks.ops == [("pin", "s1"), ("unpin", "s1")]
        first, second = fake.text_frames
        assert first["type"] == "session_op"
        assert (first["op"], first["ok"], first["session"]["pinned"]) == ("pin", True, True)
        assert (second["op"], second["ok"], second["session"]["pinned"]) == ("unpin", True, False)

    async def test_archive_passes_stop_through(self):
        tasks = OpsTasks([_session()])
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_archive", "session_id": "s1", "stop": True})
        assert tasks.ops == [("archive", "s1", True)]
        frame = fake.text_frames[0]
        assert (frame["op"], frame["ok"], frame["session"]["archived"]) == ("archive", True, True)

    async def test_archive_without_stop_defaults_to_false(self):
        tasks = OpsTasks([_session()])
        _, client = _app(tasks)
        await client.handle_control({"type": "session_archive", "session_id": "s1"})
        assert tasks.ops == [("archive", "s1", False)]

    async def test_unarchive(self):
        tasks = OpsTasks([_session(archived=True)])
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_unarchive", "session_id": "s1"})
        frame = fake.text_frames[0]
        assert (frame["op"], frame["ok"], frame["session"]["archived"]) == ("unarchive", True, False)

    async def test_failure_is_a_session_op_not_an_error_banner(self):
        tasks = OpsTasks([_session()], fail=TaskServerError("连不上"))
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_pin", "session_id": "s1"})
        [frame] = fake.text_frames
        assert frame["type"] == "session_op"
        assert frame["ok"] is False and frame["op"] == "pin" and frame["session_id"] == "s1"
        assert "没响应" in frame["message"]

    async def test_unknown_session_says_it_is_gone(self):
        tasks = OpsTasks([])
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_archive", "session_id": "nope"})
        [frame] = fake.text_frames
        assert frame["ok"] is False and "不在了" in frame["message"]

    async def test_missing_session_id(self):
        tasks = OpsTasks([_session()])
        fake, client = _app(tasks)
        await client.handle_control({"type": "session_unarchive"})
        assert tasks.ops == []
        assert fake.text_frames[0]["ok"] is False


class TestSessionList:
    async def test_snapshot_includes_archived_and_pinned(self):
        tasks = OpsTasks([_session("s1", pinned=True), _session("s2", archived=True)])
        fake, client = _app(tasks)
        await client.send_session_list()
        assert tasks.list_include_archived is True
        rows = fake.text_frames[0]["sessions"]
        assert [(r["id"], r["pinned"], r["archived"]) for r in rows] == [
            ("s1", True, False),
            ("s2", False, True),
        ]

    async def test_latest_still_skips_archived(self):
        """「最近活跃」那条路不带已归档的。"""
        tasks = OpsTasks([_session("s1")])
        _, client = _app(tasks)
        await client.handle_control({"type": "session_open", "session_id": "latest"})
        assert tasks.list_include_archived is False


class TestTaskClientPaths:
    async def test_paths_and_methods(self):
        seen: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, str(request.url).removeprefix("http://task-server")))
            row = {"id": "s1", "title": "甲", "workdir": "/p", "status": "idle", "pinned": True}
            return httpx.Response(200, json=[row] if request.method == "GET" else row)

        client = _http_client(handler)
        assert (await client.pin_agent_session("s1")).pinned is True
        await client.unpin_agent_session("s1")
        await client.unarchive_agent_session("s1")
        await client.archive_agent_session("s1", stop=True)
        await client.archive_agent_session("s1")
        await client.list_agent_sessions(include_archived=True)
        assert seen == [
            ("POST", "/sessions/s1/pin"),
            ("DELETE", "/sessions/s1/pin"),
            ("POST", "/sessions/s1/unarchive"),
            ("DELETE", "/sessions/s1?stop=true"),
            ("DELETE", "/sessions/s1"),
            ("GET", "/sessions?include_archived=true"),
        ]
