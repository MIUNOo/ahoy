# SPDX-License-Identifier: AGPL-3.0-only
"""选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）网关这一侧。

网关还是不解释，只转：会话行上的模型 / 强度字段、``session_open new`` 带上选的模型和
强度、``models_fetch`` → ``models``、``session_model`` → ``PUT /sessions/{id}/model`` →
``session_op {op: "model"}``。老 task-server 不报这些字段 / 没有这些接口时一切照旧。
"""

from __future__ import annotations

import json
from dataclasses import replace

import httpx

from test_ws_server import FakeServerConn, FakeTasks
from voice_gateway.taskclient import AgentSession, TaskClient, TaskServerError
from voice_gateway.ws_server import CONTROL_TYPES, AppClient, WsConnection


def _http(handler) -> TaskClient:
    client = TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.MockTransport(handler)
    )
    return client


ROW = {
    "id": "s1", "workdir": "/p", "status": "idle", "provider": "codex", "provider_name": "Codex (GPT)",
    "model": "gpt-6.1-sol", "model_label": "gpt-6.1-sol", "model_custom": False,
    "effort": "high", "effort_label": "高", "effort_supported": True,
}


class TestRow:
    def test_model_fields_pass_through(self):
        row = AgentSession.of(ROW).as_dict()
        assert row["model"] == "gpt-6.1-sol" and row["effort"] == "high" and row["effort_label"] == "高"
        assert row["effort_supported"] is True and row["model_custom"] is False

    def test_old_rows_have_no_model_keys(self):
        row = AgentSession.of({"id": "s1", "workdir": "/p", "status": "idle"}).as_dict()
        assert not {"model", "effort", "model_label", "effort_label"} & set(row)


class TestTaskClient:
    async def test_create_carries_model_and_effort(self):
        seen: dict = {}

        def handler(request):
            seen.update(json.loads(request.content))
            return httpx.Response(200, json=ROW)

        await _http(handler).create_agent_session("/p", provider="codex", model="gpt-6-sol", effort="ultra")
        assert seen == {"title": "", "workdir": "/p", "provider": "codex", "model": "gpt-6-sol", "effort": "ultra"}

    async def test_set_model(self):
        seen: dict = {}

        def handler(request):
            seen["method"], seen["path"] = request.method, request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json=ROW)

        session = await _http(handler).set_agent_session_model("s1", "", "high")
        assert seen == {"method": "PUT", "path": "/sessions/s1/model", "body": {"model": None, "effort": "high"}}
        assert session.effort == "high"

    async def test_provider_models(self):
        def handler(request):
            assert request.url.path == "/providers/codex/models"
            return httpx.Response(200, json={
                "provider": "codex", "default_model": "gpt-a", "source": "online", "effort": True,
                "models": [
                    {"id": "gpt-a", "name": "A", "efforts": [{"id": "low", "label": "低"}],
                     "default_effort": "low", "vision": True, "junk": 1},
                    {"name": "没有 id"},
                ],
            })

        data = await _http(handler).provider_models("codex")
        assert data == {
            "provider": "codex", "default_model": "gpt-a", "source": "online", "effort": True,
            "models": [{"id": "gpt-a", "name": "A", "efforts": [{"id": "low", "label": "低"}],
                        "default_effort": "low", "vision": True}],
        }

    async def test_old_task_server_has_no_list(self):
        data = await _http(lambda r: httpx.Response(404, json={})).provider_models("kimi")
        assert data["models"] == [] and data["source"] == "none"


class ModelTasks(FakeTasks):
    def __init__(self, *args, fail: TaskServerError | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.create_kwargs: list[dict] = []
        self.set_calls: list[tuple] = []
        self.fail = fail

    async def create_agent_session(self, workdir=None, title="", **kwargs):
        self.create_kwargs.append(kwargs)
        session = await super().create_agent_session(workdir, title)
        session = replace(session, model=kwargs.get("model") or "opus", effort=kwargs.get("effort"))
        self.sessions[0] = session
        return session

    async def provider_models(self, provider):
        return {"provider": provider, "default_model": "opus", "source": "builtin", "effort": True,
                "models": [{"id": "opus", "name": "Opus", "efforts": [], "default_effort": None}]}

    async def set_agent_session_model(self, session_id, model, effort):
        self.set_calls.append((session_id, model, effort))
        if self.fail is not None:
            raise self.fail
        return AgentSession.of({**ROW, "id": session_id, "model": model or "gpt-6.1-sol", "effort": effort})


def _client(fake, tasks) -> AppClient:
    return AppClient(WsConnection(fake), tasks)


class TestAppClient:
    async def test_new_session_takes_model_and_effort(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control(
            {"type": "session_open", "session_id": "new", "provider": "claude", "model": "sonnet", "effort": "HIGH"}
        )
        assert tasks.create_kwargs == [{"provider": "claude", "model": "sonnet", "effort": "high"}]

    async def test_junk_model_is_dropped(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control(
            {"type": "session_open", "session_id": "new", "model": "rm -rf /", "effort": "很高"}
        )
        assert tasks.create_kwargs == [{}]

    async def test_models_fetch(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control({"type": "models_fetch", "provider": "claude"})
        [frame] = fake.text_frames
        assert frame["type"] == "models" and frame["provider"] == "claude" and frame["models"][0]["id"] == "opus"

    async def test_models_fetch_when_down(self):
        class Down(ModelTasks):
            async def provider_models(self, provider):
                raise TaskServerError("连不上")

        fake = FakeServerConn()
        await _client(fake, Down()).handle_control({"type": "models_fetch", "provider": "kimi"})
        [frame] = fake.text_frames
        assert frame["type"] == "models" and frame["models"] == [] and frame["provider"] == "kimi"

    async def test_session_model_ok(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control(
            {"type": "session_model", "session_id": "s9", "model": "gpt-6-sol", "effort": "ultra"}
        )
        assert tasks.set_calls == [("s9", "gpt-6-sol", "ultra")]
        [frame] = fake.text_frames
        assert frame["type"] == "session_op" and frame["op"] == "model" and frame["ok"] is True
        assert frame["session"]["model"] == "gpt-6-sol"

    async def test_session_model_reset_to_default(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control({"type": "session_model", "session_id": "s9"})
        assert tasks.set_calls == [("s9", None, None)]

    async def test_session_model_refused_in_chinese(self):
        fail = TaskServerError('PUT /sessions/s9/model 返回 422：{"detail":"通义千问 不支持调强度"}', status_code=422)
        fake, tasks = FakeServerConn(), ModelTasks(fail=fail)
        await _client(fake, tasks).handle_control({"type": "session_model", "session_id": "s9", "effort": "high"})
        [frame] = fake.text_frames
        assert frame == {"type": "session_op", "op": "model", "session_id": "s9", "ok": False,
                         "message": "通义千问 不支持调强度"}

    async def test_session_model_needs_a_session(self):
        fake, tasks = FakeServerConn(), ModelTasks()
        await _client(fake, tasks).handle_control({"type": "session_model"})
        assert fake.text_frames[0]["ok"] is False and tasks.set_calls == []

    def test_frames_are_registered(self):
        assert {"models_fetch", "session_model"} <= CONTROL_TYPES
