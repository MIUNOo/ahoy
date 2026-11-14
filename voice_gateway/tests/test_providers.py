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


class TestControlFrameRegistered:
    """``providers_fetch`` 得登记在 ``CONTROL_TYPES`` 里（2026-11-08）。

    当初只在 ``handle_control`` 写了分支，读循环不认，一路掉进「未知的 WS 文本帧」——
    网关日志里一排 warning，手机上的新会话页永远没有「AI」选择器。上面那两条测试
    直接调 ``handle_control``，绕过了读循环，所以没抓到。
    """

    def test_providers_fetch_is_a_control_frame(self):
        from voice_gateway.ws_server import CONTROL_TYPES

        assert "providers_fetch" in CONTROL_TYPES

    def test_every_handle_control_branch_is_registered(self):
        # 防同一个坑第三次（status、providers_fetch 都栽过）：handle_control 里
        # 每一个 ``kind == "..."`` 分支，读循环都得放行。
        import inspect
        import re

        from voice_gateway.ws_server import CONTROL_TYPES, SESSION_OPS

        source = inspect.getsource(AppClient.handle_control)
        kinds = set(re.findall(r'kind == "([a-z_]+)"', source))
        assert "providers_fetch" in kinds
        assert kinds - CONTROL_TYPES == set()
        assert set(SESSION_OPS) <= CONTROL_TYPES
