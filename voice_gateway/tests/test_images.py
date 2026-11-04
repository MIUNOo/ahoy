# SPDX-License-Identifier: AGPL-3.0-only
"""发图片在网关这一侧（2026-11-01）。

图片存在 task-server（挂在会话上「待发」），网关只转发：

- ``image_upload`` → ``POST /sessions/{id}/images`` → ``image_ack``；失败带中文 ``message``；
- ``image_discard`` → ``DELETE`` → ``image_pending``（整份）；
- ``image_fetch`` → ``GET`` → ``image``（取不到带 ``error``）；
- task-server 推的 ``images`` 事件 → 只给绑着那个会话的连接发 ``image_pending``；
- 绑定会话时对一次托盘；
- App 那条路派活带 ``attach_images``，电话入口（不带会话）不带；
- 日志里没有 base64。
"""

from __future__ import annotations

import asyncio
import json

import httpx
import structlog

from voice_gateway import ws_server
from voice_gateway.taskclient import ServerEvent, TaskServerError
from voice_gateway.ws_server import AppClient, WsConnection, WsTransport

from test_taskclient import _client as _http_client
from test_ws_server import FakeServerConn, FakeTasks, _session

B64 = "/9j/4AAQSkZJRgABAQ" * 50


class ImageTasks(FakeTasks):
    def __init__(self, sessions=None, *, fail: TaskServerError | None = None) -> None:
        super().__init__(sessions or [_session("s1")])
        self.fail = fail
        self.uploads: list[tuple] = []
        self.pending_list: list[dict] = []
        self.discards: list[tuple[str, str]] = []
        self.fetches: list[tuple[str, str, str]] = []

    async def upload_image(self, agent_session_id, *, data, thumb, width, height):
        if self.fail is not None:
            raise self.fail
        self.uploads.append((agent_session_id, len(data), len(thumb), width, height))
        image = {"id": f"img{len(self.uploads)}", "width": width, "height": height}
        self.pending_list.append(image)
        return {"image": image, "pending": list(self.pending_list)}

    async def pending_images(self, agent_session_id):
        if self.fail is not None:
            raise self.fail
        return list(self.pending_list)

    async def discard_image(self, agent_session_id, image_id):
        if self.fail is not None:
            raise self.fail
        self.discards.append((agent_session_id, image_id))
        self.pending_list = [i for i in self.pending_list if i["id"] != image_id]
        return list(self.pending_list)

    async def fetch_image(self, agent_session_id, image_id, variant):
        if self.fail is not None:
            raise self.fail
        self.fetches.append((agent_session_id, image_id, variant))
        return {"image_id": image_id, "variant": variant, "width": 4, "height": 3, "data": B64}


def _app(tasks) -> tuple[FakeServerConn, AppClient]:
    fake = FakeServerConn()
    return fake, AppClient(WsConnection(fake), tasks)


def _upload(**over) -> dict:
    return {"type": "image_upload", "upload_id": "u1", "session_id": "s1",
            "data": B64, "thumb": B64[:40], "width": 1568, "height": 1176, **over}


class TestRegistered:
    def test_control_types(self):
        for kind in ("image_upload", "image_discard", "image_fetch"):
            assert kind in ws_server.CONTROL_TYPES

    def test_protocol_table_lists_them(self):
        for name in ("image_upload", "image_discard", "image_fetch", "image_ack", "image_pending"):
            assert name in ws_server.__doc__

    def test_capability_is_advertised(self):
        assert "images" in ws_server.GATEWAY_CAPABILITIES


class TestUpload:
    async def test_relays_and_acks(self):
        tasks = ImageTasks()
        fake, app = _app(tasks)
        await app.handle_control(_upload())
        assert tasks.uploads == [("s1", len(B64), 40, 1568, 1176)]
        [ack] = fake.text_frames
        assert ack == {"type": "image_ack", "upload_id": "u1", "session_id": "s1", "ok": True,
                       "image": {"id": "img1", "width": 1568, "height": 1176}}

    async def test_defaults_to_the_bound_session(self):
        tasks = ImageTasks()
        fake, app = _app(tasks)
        app.agent_session_id = "s1"
        await app.handle_control(_upload(session_id=None))
        assert tasks.uploads[0][0] == "s1"

    async def test_bad_frames_are_refused_without_calling_the_server(self):
        tasks = ImageTasks()
        fake, app = _app(tasks)
        await app.handle_control(_upload(session_id="../tasks"))
        await app.handle_control(_upload(data=""))
        await app.handle_control(_upload(width="1568"))
        assert tasks.uploads == []
        assert [f["ok"] for f in fake.text_frames] == [False, False, False]
        assert all(f["upload_id"] == "u1" for f in fake.text_frames)

    async def test_full_tray_message_comes_from_the_server(self):
        exc = TaskServerError('POST /sessions/s1/images 返回 409：{"detail":"一次最多带 4 张图"}',
                              status_code=409)
        fake, app = _app(ImageTasks(fail=exc))
        await app.handle_control(_upload())
        assert fake.text_frames[0]["ok"] is False
        assert fake.text_frames[0]["message"] == "一次最多带 4 张图"

    async def test_old_task_server_says_restart(self):
        exc = TaskServerError('POST /sessions/s1/images 返回 404：{"detail":"Not Found"}',
                              status_code=404)
        fake, app = _app(ImageTasks(fail=exc))
        await app.handle_control(_upload())
        assert "版本旧" in fake.text_frames[0]["message"]

    async def test_base64_never_reaches_the_log(self):
        with structlog.testing.capture_logs() as logs:
            fake, app = _app(ImageTasks())
            await app.handle_control(_upload())
            fake2, app2 = _app(ImageTasks(fail=TaskServerError("连不上")))
            await app2.handle_control(_upload())
        assert logs, "上传要留一行日志（id、尺寸）"
        assert B64[:40] not in repr(logs)


class TestDiscardAndFetch:
    async def test_discard_sends_the_new_tray(self):
        tasks = ImageTasks()
        tasks.pending_list = [{"id": "a", "width": 1, "height": 1}, {"id": "b", "width": 1, "height": 1}]
        fake, app = _app(tasks)
        await app.handle_control({"type": "image_discard", "session_id": "s1", "image_id": "a"})
        assert tasks.discards == [("s1", "a")]
        assert fake.text_frames == [{"type": "image_pending", "session_id": "s1",
                                     "images": [{"id": "b", "width": 1, "height": 1}]}]

    async def test_fetch_relays_thumb_or_full(self):
        tasks = ImageTasks()
        fake, app = _app(tasks)
        await app.handle_control({"type": "image_fetch", "session_id": "s1", "image_id": "a", "variant": "full"})
        await app.handle_control({"type": "image_fetch", "session_id": "s1", "image_id": "a"})
        assert tasks.fetches == [("s1", "a", "full"), ("s1", "a", "thumb")]
        assert fake.text_frames[0] == {"type": "image", "session_id": "s1", "image_id": "a",
                                       "variant": "full", "width": 4, "height": 3, "data": B64}

    async def test_fetch_failure_names_the_image(self):
        exc = TaskServerError("GET 返回 404：没有", status_code=404)
        fake, app = _app(ImageTasks(fail=exc))
        await app.handle_control({"type": "image_fetch", "session_id": "s1", "image_id": "a"})
        [frame] = fake.text_frames
        assert frame["type"] == "image" and frame["image_id"] == "a" and frame["error"]


class TestPendingTray:
    async def test_bind_sends_the_tray(self):
        tasks = ImageTasks()
        tasks.pending_list = [{"id": "a", "width": 1, "height": 1}]
        fake, app = _app(tasks)
        await app.handle_control({"type": "session_open", "session_id": "s1"})
        frames = [f for f in fake.text_frames if f["type"] == "image_pending"]
        assert frames == [{"type": "image_pending", "session_id": "s1", "images": tasks.pending_list}]

    async def test_old_task_server_means_no_tray_frame(self):
        exc = TaskServerError("GET 返回 404", status_code=404)
        fake, app = _app(ImageTasks(fail=exc))
        await app.handle_control({"type": "session_open", "session_id": "s1"})
        assert not [f for f in fake.text_frames if f["type"] == "image_pending"]

    async def test_images_event_only_reaches_the_bound_session(self):
        fake, app = _app(ImageTasks())
        app.agent_session_id = "s1"
        await app.deliver(ServerEvent(seq=1, type="images", data={"session_id": "s2", "images": []}))
        assert fake.text_frames == []
        images = [{"id": "a", "width": 1, "height": 1}]
        await app.deliver(ServerEvent(seq=2, type="images", data={"session_id": "s1", "images": images}))
        assert fake.text_frames == [{"type": "image_pending", "session_id": "s1", "images": images}]


class TestTransportRunsImagesInTheBackground:
    async def test_upload_does_not_block_the_audio_frames(self):
        """图片帧放后台跑：它后面的音频帧照样马上吐出来。"""
        release = asyncio.Event()
        handled: list[str] = []

        async def on_control(msg):
            await release.wait()
            handled.append(msg["type"])

        fake = FakeServerConn([json.dumps(_upload()), b"\x00" * 320])
        transport = WsTransport(WsConnection(fake), on_control=on_control)
        events = []
        async for event in transport.events():
            events.append(event)
        assert len(events) == 1 and handled == []
        release.set()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert handled == ["image_upload"]


class TestTaskClient:
    async def test_paths(self):
        seen: list[tuple[str, str]] = []
        bodies: list[dict] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.method, str(request.url).removeprefix("http://task-server")))
            if request.content:
                bodies.append(json.loads(request.content))
            if request.url.path == "/tasks":
                return httpx.Response(200, json={"spoken": "收到", "session_id": "s1",
                                                 "images": [{"id": "a", "width": 1, "height": 1}]})
            return httpx.Response(200, json={"image": {"id": "a"}, "pending": [], "data": "x"})

        client = _http_client(handler)
        await client.upload_image("s1", data="d", thumb="t", width=2, height=3)
        await client.pending_images("s1")
        await client.discard_image("s1", "a")
        await client.fetch_image("s1", "a", "full")
        reply = await client.dispatch("看图", "app", "s1")
        await client.dispatch("电话入口", "1000")
        assert seen == [
            ("POST", "/sessions/s1/images"),
            ("GET", "/sessions/s1/images"),
            ("DELETE", "/sessions/s1/images/a"),
            ("GET", "/sessions/s1/images/a?variant=full"),
            ("POST", "/tasks"),
            ("POST", "/tasks"),
        ]
        assert bodies[0] == {"data": "d", "thumb": "t", "width": 2, "height": 3}
        assert bodies[1]["attach_images"] is True
        assert "attach_images" not in bodies[2]
        assert reply.images == ({"id": "a", "width": 1, "height": 1},)


class TestAgentImage:
    """agent 发给用户的图（2026-11-01 下半篇）：transcript 原样转发，通话里实时来的念一句提示。"""

    @staticmethod
    def _event(seq: int, session_id: str = "s1", count: int = 1) -> ServerEvent:
        images = [{"id": f"a{i}", "width": 4, "height": 3} for i in range(count)]
        return ServerEvent(seq=seq, type="transcript", data={
            "session_id": session_id, "task_id": "t1", "seq": seq, "ts": "now",
            "kind": "agent_image", "payload": {"images": images, "caption": "看", "name": "x.png"},
        })

    def _wired(self, *, in_call: bool):
        fake, app = _app(ImageTasks())
        app.agent_session_id = "s1"
        app.call_probe = lambda: in_call
        cues: list[int] = []
        app.on_agent_image = cues.append
        return fake, app, cues

    async def test_relayed_as_a_transcript_line(self):
        fake, app, _ = self._wired(in_call=False)
        await app.deliver(self._event(5))
        [frame] = fake.text_frames
        assert frame["type"] == "transcript" and frame["event"]["kind"] == "agent_image"
        assert frame["event"]["payload"]["images"][0]["id"] == "a0"

    async def test_cue_only_in_a_call_and_only_once(self):
        _, app, cues = self._wired(in_call=True)
        await app.deliver(self._event(5, count=2))
        await app.deliver(self._event(5, count=2))  # 补齐和实时流重叠：同一条不再念
        assert cues == [2]
        _, idle, idle_cues = self._wired(in_call=False)
        await idle.deliver(self._event(5))
        assert idle_cues == []

    async def test_other_sessions_and_history_are_silent(self):
        _, app, cues = self._wired(in_call=True)
        await app.deliver(self._event(6, session_id="s2"))
        app.last_seq = 10
        await app.deliver(self._event(7))  # 已经发过的旧行
        assert cues == []

    def test_cue_text(self):
        assert ws_server.agent_image_cue(1) == "发来一张图"
        assert ws_server.agent_image_cue(2) == "发来两张图"
        assert ws_server.agent_image_cue(9) == "发来几张图"
