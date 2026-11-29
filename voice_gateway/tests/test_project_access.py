# SPDX-License-Identifier: AGPL-3.0-only
"""选项目（2026-11-28，docs/2026-11-28-选项目.md）网关这一侧。

最要紧的一条：**手机这条路上没有任何办法加白名单或批准申请**。这里用两种办法盯着：
对每一种控制帧都发一遍、看网关到底向 task-server 发了哪些请求；再直接查源码里有没有
本机管理接口的路径和口令头。
"""

from __future__ import annotations

import inspect
import json

import httpx

from test_ws_server import FakeServerConn, FakeTasks
from voice_gateway import taskclient, ws_server
from voice_gateway.taskclient import ServerEvent, TaskClient, TaskServerError
from voice_gateway.ws_server import CONTROL_TYPES, AppClient, WsConnection

PID = "p_0123456789abcdef"


def _http(handler) -> TaskClient:
    client = TaskClient("http://task-server")
    client._http = httpx.AsyncClient(
        base_url="http://task-server", transport=httpx.MockTransport(handler)
    )
    return client


class ProjectTasks(FakeTasks):
    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.requested: list[tuple] = []
        self.favorited: list[tuple] = []
        self.opened_with: list[dict] = []
        self.fail: TaskServerError | None = None
        self.access_result = {"request_id": "ar_1", "id": PID, "state": "pending", "message": "等 Mac"}

    async def create_agent_session(self, workdir=None, title="", **extra):
        self.opened_with.append({"workdir": workdir, **extra})
        if self.fail is not None:
            raise self.fail
        return await super().create_agent_session(workdir, title)

    async def list_projects(self, refresh=False):
        return {"items": [{"id": PID, "name": "foo", "path": "~/foo"}], "default_id": PID, "refresh": refresh}

    async def set_project_favorite(self, project_id, on):
        self.favorited.append((project_id, on))
        return {}

    async def request_project_access(self, project_id=None, path=None):
        self.requested.append((project_id, path))
        if self.fail is not None:
            raise self.fail
        return self.access_result


def _setup():
    fake, tasks = FakeServerConn(), ProjectTasks()
    return fake, tasks, AppClient(WsConnection(fake), tasks)


def _frames(fake, kind):
    return [json.loads(f) for f in fake.sent if isinstance(f, str) and json.loads(f)["type"] == kind]


class TestFrames:
    def test_registered_and_advertised(self):
        for kind in ("projects_fetch", "project_favorite", "project_access_request"):
            assert kind in CONTROL_TYPES
        assert "projects" in ws_server.GATEWAY_CAPABILITIES

    async def test_projects_fetch(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "projects_fetch", "refresh": True})
        frame = _frames(fake, "projects")[0]
        assert frame["default_id"] == PID and frame["items"][0]["path"] == "~/foo" and frame["refresh"] is True

    async def test_projects_fetch_degrades_to_empty(self):
        class Down(ProjectTasks):
            async def list_projects(self, refresh=False):
                raise TaskServerError("down")

        fake = FakeServerConn()
        await AppClient(WsConnection(fake), Down()).handle_control({"type": "projects_fetch"})
        assert _frames(fake, "projects")[0]["items"] == []

    async def test_favorite_then_fresh_list(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "project_favorite", "id": PID, "on": True})
        assert tasks.favorited == [(PID, True)] and _frames(fake, "projects")

    async def test_favorite_rejects_junk_ids(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "project_favorite", "id": "../../etc", "on": True})
        assert tasks.favorited == [] and _frames(fake, "error")[0]["code"] == "project_unknown"

    async def test_access_request_acks_pending_and_result_goes_to_requester_only(self):
        fake, tasks, client = _setup()
        other_fake = FakeServerConn()
        other = AppClient(WsConnection(other_fake), tasks)
        await client.handle_control({"type": "project_access_request", "id": PID})
        assert tasks.requested == [(PID, None)]
        assert _frames(fake, "project_access")[0]["state"] == "pending"
        event = ServerEvent(1, "project_access", {
            "request_id": "ar_1", "id": PID, "state": "allowed_once", "message": "ok"})
        await client.deliver(event)
        await other.deliver(event)
        got = _frames(fake, "project_access")
        assert got[-1]["state"] == "allowed_once" and got[-1]["request_id"] == "ar_1"
        assert _frames(other_fake, "project_access") == []

    async def test_pending_prompt_for_the_mac_is_never_forwarded(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "project_access_request", "id": PID})
        before = len(fake.sent)
        await client.deliver(ServerEvent(2, "access_request", {"id": "ar_1", "full_path": "/Users/x/secret"}))
        assert len(fake.sent) == before

    async def test_access_request_by_path(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "project_access_request", "path": " ~/code/foo "})
        assert tasks.requested == [(None, "~/code/foo")]

    async def test_access_error_carries_code(self):
        fake, tasks, client = _setup()
        tasks.fail = TaskServerError("x", status_code=429, body={"detail": "刚被拒绝过", "code": "access_cooldown"})
        await client.handle_control({"type": "project_access_request", "id": PID})
        err = _frames(fake, "error")[0]
        assert err["code"] == "access_cooldown" and err["message"] == "刚被拒绝过"

    async def test_session_open_by_project_id(self):
        fake, tasks, client = _setup()
        await client.handle_control(
            {"type": "session_open", "session_id": "new", "project_id": PID, "workdir": "/ignored"}
        )
        assert tasks.opened_with[0]["project_id"] == PID

    async def test_session_open_ignores_malformed_project_id(self):
        fake, tasks, client = _setup()
        await client.handle_control({"type": "session_open", "session_id": "new", "project_id": "../x"})
        assert "project_id" not in tasks.opened_with[0]

    async def test_not_allowed_becomes_a_readable_error_with_request_hint(self):
        fake, tasks, client = _setup()
        tasks.fail = TaskServerError(
            "boom", status_code=403,
            body={"detail": "~/foo 不在允许的文件夹里", "code": "workdir_not_allowed",
                  "can_request": True, "project_id": PID},
        )
        await client.handle_control({"type": "session_open", "session_id": "new", "project_id": PID})
        err = _frames(fake, "error")[0]
        assert err == {"type": "error", "message": "~/foo 不在允许的文件夹里",
                       "code": "workdir_not_allowed", "project_id": PID, "can_request": True}


class TestTaskClient:
    async def test_create_session_by_project_id_sends_no_workdir(self):
        seen: dict = {}

        def handler(req):
            seen.update(json.loads(req.content))
            return httpx.Response(200, json={"id": "s", "workdir": "/p", "status": "idle"})

        await _http(handler).create_agent_session("/ignored", project_id=PID)
        assert seen == {"title": "", "project_id": PID}

    async def test_error_body_is_kept(self):
        def handler(req):
            return httpx.Response(403, json={"detail": "不行", "code": "workdir_not_allowed"})

        try:
            await _http(handler).create_agent_session("/x")
        except TaskServerError as exc:
            assert exc.body == {"detail": "不行", "code": "workdir_not_allowed"} and exc.status_code == 403
        else:
            raise AssertionError

    async def test_list_projects_old_server(self):
        data = await _http(lambda r: httpx.Response(404, json={"detail": "x"})).list_projects()
        assert data == {"items": [], "default_id": None}


FORBIDDEN_PATHS = ("/allowed-dirs", "/resolve")


class TestPhoneCannotApproveOrAdd:
    def test_gateway_source_has_no_management_entry_points(self):
        for module in (taskclient, ws_server):
            source = inspect.getsource(module)
            for needle in ("allowed-dirs", "/resolve", "X-Console-Token", "console_token", "allow_once", "add_to_list"):
                assert needle not in source, (module.__name__, needle)

    async def test_no_control_frame_reaches_a_management_endpoint(self):
        seen: list[httpx.Request] = []

        def handler(req: httpx.Request) -> httpx.Response:
            seen.append(req)
            return httpx.Response(200, json={"items": [], "state": "pending", "id": PID, "providers": []})

        tasks = _http(handler)
        probes = [
            {"id": PID, "path": "/Users/x/y", "decision": "allow_once", "on": True, "state": "added",
             "session_id": "s1", "task_id": "t1", "refresh": True, "approve": True,
             "action": "add_to_list", "lang": "en", "workdir": "/", "project_id": PID},
        ]
        for kind in sorted(CONTROL_TYPES):
            for extra in probes:
                fake = FakeServerConn()
                client = AppClient(WsConnection(fake), tasks)
                try:
                    await client.handle_control({"type": kind, **extra})
                except Exception:
                    pass
        assert seen, "probe made no requests at all"
        for req in seen:
            assert not req.url.path.startswith(FORBIDDEN_PATHS[0]), req.url
            assert not req.url.path.endswith(FORBIDDEN_PATHS[1]), req.url
            assert "x-console-token" not in {k.lower() for k in req.headers}
            assert not (req.url.path.startswith("/projects/access-requests") and req.method != "POST"), req
        await tasks.aclose()

    def test_there_is_no_client_method_for_it(self):
        names = {n for n, _ in inspect.getmembers(TaskClient, inspect.isfunction)}
        assert not {n for n in names if "resolve_access" in n or "allowed_dir" in n or "approve_project" in n}
