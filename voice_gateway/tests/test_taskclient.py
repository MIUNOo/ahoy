# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 客户端测试（M3 新增的那几条）。

老接口（派活、批准、播报队列）由 test_dialog / test_announcer 用假客户端覆盖，
这里只测**真的走 HTTP 那一层**的东西：SSE 怎么解析、会话接口打到哪个路径、
按钮打的是 request_id 而不是 task_id。

用 ``httpx.MockTransport`` 而不是起一个真服务：要验的是"我们发出去的请求长
什么样、收回来的字节怎么解析"，这两件事都不需要对面真有个服务器。
"""

from __future__ import annotations

import json

import httpx
import pytest

from voice_gateway.taskclient import AgentSession, TaskClient, TaskServerError


def _client(handler) -> TaskClient:
    client = TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.MockTransport(handler)
    )
    return client


def _sse(*blocks: str) -> httpx.Response:
    """把几段 SSE 文本变成一个流式响应。"""

    async def body():
        for block in blocks:
            yield block.encode("utf-8")

    return httpx.Response(200, content=body(), headers={"content-type": "text/event-stream"})


class TestDispatch:
    async def test_carries_the_agent_session(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(
                200, json={"spoken": "收到", "task_id": "t1", "session_id": "s1"}
            )

        reply = await _client(handler).dispatch("干活", "1000", "s1")
        assert seen["session_id"] == "s1"
        assert reply.agent_session_id == "s1"

    async def test_without_one_the_field_is_omitted(self):
        """不带 session_id 是电话入口的默认行为：由服务端落到最近活跃的会话。

        必须是"不带这个字段"而不是"带一个 null"——服务端那边 None 和缺省
        走的是同一条路，但缺省这件事本身是协议的一部分，别指望对面永远宽容。
        """
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"spoken": "收到", "session_id": "s9"})

        reply = await _client(handler).dispatch("干活", "1000")
        assert "session_id" not in seen
        # 服务端替我们选了一个，回复里带着
        assert reply.agent_session_id == "s9"


class TestAgentSessions:
    async def test_list_maps_the_rows(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/sessions"
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "s1",
                        "title": "改 README",
                        "workdir": "/proj",
                        "status": "waiting",
                        "last_active_at": "2026-09-07T00:00:00+00:00",
                        "claude_session_id": "c-1",
                        "archived": False,
                    }
                ],
            )

        [session] = await _client(handler).list_agent_sessions()
        assert session == AgentSession(
            id="s1",
            title="改 README",
            workdir="/proj",
            status="waiting",
            last_active_at="2026-09-07T00:00:00+00:00",
            claude_session_id="c-1",
        )

    async def test_create_posts_the_workdir(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(
                200,
                json={"id": "s2", "title": "", "workdir": "/proj/x", "status": "idle"},
            )

        session = await _client(handler).create_agent_session("/proj/x")
        assert seen == {"title": "", "workdir": "/proj/x"}
        assert session.id == "s2"

    async def test_rename_uses_patch(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "PATCH"
            assert json.loads(request.content) == {"title": "新名字"}
            return httpx.Response(
                200,
                json={"id": "s1", "title": "新名字", "workdir": "/p", "status": "idle"},
            )

        assert (await _client(handler).rename_agent_session("s1", "新名字")).title == "新名字"

    async def test_archive_uses_delete(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.method == "DELETE"
            return httpx.Response(
                200,
                json={
                    "id": "s1", "title": "甲", "workdir": "/p", "status": "idle",
                    "archived": True,
                },
            )

        assert (await _client(handler).archive_agent_session("s1")).archived is True

    async def test_transcript_passes_the_cursor(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["after"] == "12"
            return httpx.Response(200, json={"session_id": "s1", "events": [{"seq": 13}]})

        events = await _client(handler).agent_session_transcript("s1", after=12)
        assert events == [{"seq": 13}]

    async def test_diff_is_fetched_by_session_and_id(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/sessions/s1/diffs/d9"
            return httpx.Response(200, json={"diff_id": "d9", "rows": [["+", None, 1, "x"]]})

        data = await _client(handler).agent_session_diff("s1", "d9")
        assert data["rows"] == [["+", None, 1, "x"]]

    async def test_a_missing_diff_keeps_its_status_code(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"detail": "没有这份 diff"})

        with pytest.raises(TaskServerError) as info:
            await _client(handler).agent_session_diff("s1", "nope")
        assert info.value.status_code == 404

    async def test_an_error_is_reported_not_swallowed(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(404, text="没有这个会话")

        with pytest.raises(TaskServerError):
            await _client(handler).get_agent_session("nope")


class TestPermissionButtons:
    async def test_decide_hits_the_request_id(self):
        """按的是 request_id，不是 task_id —— 那才是"这一次调用"本身。"""
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"spoken": "好的", "task_id": "t1"})

        await _client(handler).decide_permission("req-9", "allow_always")
        assert seen["path"] == "/permissions/req-9"
        assert seen["body"] == {"decision": "allow_always"}

    async def test_answer_hits_the_answer_route(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={"spoken": "好的"})

        await _client(handler).answer_permission("req-9", 2)
        assert seen["path"] == "/permissions/req-9/answer"
        assert seen["body"] == {"choice": 2}


class TestEventStream:
    """SSE 解析。断线补齐全靠 ``id:``，串台与否全靠 ``event:``。"""

    async def test_parses_id_type_and_data(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params["after"] == "3"
            return _sse(
                ": connected\n\n",
                'id: 4\nevent: session\ndata: {"id": "s1", "status": "running"}\n\n',
                'id: 5\nevent: transcript\ndata: {"session_id": "s1", "seq": 7}\n\n',
            )

        events = [e async for e in _client(handler).events(after=3)]
        assert [(e.seq, e.type) for e in events] == [(4, "session"), (5, "transcript")]
        assert events[1].data == {"session_id": "s1", "seq": 7}

    async def test_keepalive_comments_are_skipped(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return _sse(": ping\n\n", ": ping\n\n", 'id: 1\nevent: task\ndata: {}\n\n')

        events = [e async for e in _client(handler).events()]
        assert [e.type for e in events] == ["task"]

    async def test_a_broken_payload_does_not_kill_the_stream(self):
        """漏一条事件比断线好：后面还有很多条要送。"""

        def handler(request: httpx.Request) -> httpx.Response:
            return _sse(
                "id: 1\nevent: session\ndata: {不是 JSON\n\n",
                'id: 2\nevent: session\ndata: {"id": "s2"}\n\n',
            )

        events = [e async for e in _client(handler).events()]
        assert [e.data for e in events] == [{}, {"id": "s2"}]

    async def test_a_dead_stream_raises_a_task_server_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="服务重启中")

        with pytest.raises(TaskServerError):
            [e async for e in _client(handler).events()]
