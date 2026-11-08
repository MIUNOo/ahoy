# SPDX-License-Identifier: AGPL-3.0-only
"""多接口（2026-11-05，docs/2026-11-05-多接口.md）网关这一侧。

网关不解释接口，只做三件事：会话行上的 ``provider`` / ``provider_name`` 原样转、
``session_open new`` 把 App 选的接口带给 task-server、``providers_fetch`` 转一份
「能选哪几家」（只有 id / 名字 / 看不看图，没有 Key）。老 task-server 不报这些
字段 / 没有这个接口时一切照旧。
"""

from __future__ import annotations

import json
from dataclasses import replace

import httpx

from test_ws_server import FakeServerConn, FakeTasks
from voice_gateway.taskclient import AgentSession, TaskClient, TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection


def _http(handler) -> TaskClient:
    client = TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.MockTransport(handler)
    )
    return client


class TestAgentSessionRow:
    def test_provider_is_passed_through(self):
        row = AgentSession.of(
            {"id": "s1", "workdir": "/p", "status": "idle",
             "provider": "deepseek", "provider_name": "DeepSeek"}
        ).as_dict()
        assert row["provider"] == "deepseek" and row["provider_name"] == "DeepSeek"

    def test_old_task_server_rows_have_no_provider_keys(self):
        row = AgentSession.of({"id": "s1", "workdir": "/p", "status": "idle"}).as_dict()
        assert "provider" not in row and "provider_name" not in row


class TestTaskClient:
    async def test_create_carries_the_provider(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "s2", "workdir": "/p", "status": "idle",
                "provider": "kimi", "provider_name": "Kimi",
            })

        session = await _http(handler).create_agent_session("/p", provider="kimi")
        assert seen == {"title": "", "workdir": "/p", "provider": "kimi"}
        assert session.provider_name == "Kimi"

    async def test_create_without_provider_sends_no_key(self):
        seen: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen.update(json.loads(request.content))
            return httpx.Response(200, json={"id": "s2", "workdir": "/p", "status": "idle"})

        await _http(handler).create_agent_session("/p")
        assert "provider" not in seen

    async def test_available_providers(self):
        def handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/providers"
            assert request.url.params["available"] == "true"
            return httpx.Response(200, json={
                "default": "deepseek",
                "providers": [
                    {"id": "claude", "name": "Claude", "vision": True},
                    {"id": "deepseek", "name": "DeepSeek", "vision": True, "extra": "x"},
                ],
            })

        data = await _http(handler).available_providers()
        assert data == {
            "default": "deepseek",
            "providers": [
                {"id": "claude", "name": "Claude", "vision": True},
                {"id": "deepseek", "name": "DeepSeek", "vision": True},
            ],
        }

    async def test_old_task_server_means_no_choice(self):
        data = await _http(lambda r: httpx.Response(404, json={"detail": "Not Found"})).available_providers()
        assert data == {"default": "claude", "providers": []}


class ProviderTasks(FakeTasks):
    def __init__(self, *args, fail: TaskServerError | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.providers_asked: list[str | None] = []
        self.fail = fail

    async def create_agent_session(self, workdir=None, title="", provider=None):
        self.providers_asked.append(provider)
        if self.fail is not None:
            raise self.fail
        session = await super().create_agent_session(workdir, title)
        session = replace(
            session, provider=provider,
            provider_name={"glm": "智谱 GLM"}.get(provider or "", provider),
        )
        self.sessions[0] = session
        return session

    async def available_providers(self):
        return {"default": "glm", "providers": [{"id": "claude", "name": "Claude", "vision": True},
                                                {"id": "glm", "name": "智谱 GLM", "vision": False}]}


def _client(fake, tasks) -> AppClient:
    return AppClient(WsConnection(fake), tasks)


class TestAppClient:
    async def test_new_session_takes_the_chosen_provider(self):
        fake, tasks = FakeServerConn(), ProviderTasks()
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "new", "provider": "glm"})
        assert tasks.providers_asked == ["glm"]
        bound = next(f for f in fake.text_frames if f["type"] == "session_event")
        assert bound["session"]["provider_name"] == "智谱 GLM"

    async def test_no_provider_means_the_default(self):
        fake, tasks = FakeServerConn(), ProviderTasks()
        await _client(fake, tasks).handle_control({"type": "session_open", "session_id": "new"})
        assert tasks.providers_asked == [None]

    async def test_junk_provider_is_ignored(self):
        fake, tasks = FakeServerConn(), ProviderTasks()
        await _client(fake, tasks).handle_control(
            {"type": "session_open", "session_id": "new", "provider": "../etc 我"}
        )
        assert tasks.providers_asked == [None]

    async def test_old_fake_without_provider_kwarg_still_works(self):
        """App 没带 provider 时不往 create_agent_session 塞这个参数（老实现不认）。"""
        fake, tasks = FakeServerConn(), FakeTasks()
        await _client(fake, tasks).handle_control({"type": "session_open", "session_id": "new"})
        assert tasks.created == [None]

    async def test_unusable_provider_is_a_chinese_error(self):
        fail = TaskServerError(
            'POST /sessions 返回 422：{"detail":"Kimi 还没填好 Key，先在 Mac 控制台「…」›「AI 接口」里填"}',
            status_code=422,
        )
        fake, tasks = FakeServerConn(), ProviderTasks(fail=fail)
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "new", "provider": "kimi"})
        [frame] = fake.text_frames
        assert frame == {"type": "error", "message": "Kimi 还没填好 Key，先在 Mac 控制台「…」›「AI 接口」里填"}
        assert client.agent_session_id is None

    async def test_providers_fetch(self):
        fake, tasks = FakeServerConn(), ProviderTasks()
        await _client(fake, tasks).handle_control({"type": "providers_fetch"})
        [frame] = fake.text_frames
        assert frame["type"] == "providers" and frame["default"] == "glm"
        assert [p["id"] for p in frame["providers"]] == ["claude", "glm"]

    async def test_providers_fetch_when_task_server_is_down(self):
        class Down(ProviderTasks):
            async def available_providers(self):
                raise TaskServerError("连不上")

        fake = FakeServerConn()
        await _client(fake, Down()).handle_control({"type": "providers_fetch"})
        assert fake.text_frames == [{"type": "providers", "default": "claude", "providers": []}]
