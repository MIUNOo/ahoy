# SPDX-License-Identifier: AGPL-3.0-only
"""发图片给 agent（2026-11-01）：传上来挂在会话上「待发」，下一句话派活时整批带走。

- 只收 JPEG（看魔数）、限大小、限尺寸、每个会话最多 4 张待发；
- ✕ 删待发（文件一起删），已经发出去的不让删；
- ``POST /tasks {attach_images: true}`` 才带图，回复里列出带了哪几张，待发清空；
- 每次待发变了推一条 ``images`` 事件（网关转成 ``image_pending`` 帧）；
- runner 有图时用 stream-json 用户消息（文字块 + base64 图片块）发给模型，
  transcript 的 ``user_instruction`` 只带 ``{id, width, height}``，不带字节。
"""

from __future__ import annotations

import asyncio
import base64
import sqlite3
from typing import Any

import pytest
from fastapi.testclient import TestClient

from task_server.api import ActiveProject, create_app
from task_server.events import EVENT_IMAGES
from task_server.executor import TaskExecutor
from task_server.images import MAX_IMAGE_BYTES, StoredImage, content_blocks
from task_server.policy import ExecutionPolicy
from task_server.runner import Decision
from task_server.store import TaskStore

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"full"
THUMB = b"\xff\xd8\xff\xe0" + b"\x00" * 16 + b"thumb"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def upload(data: bytes = JPEG, thumb: bytes = THUMB, width=1568, height=1176) -> dict:
    return {"data": b64(data), "thumb": b64(thumb), "width": width, "height": height}


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "projects"
    root.mkdir()
    return root


@pytest.fixture
def store(tmp_path):
    return TaskStore(tmp_path / "data" / "tasks.db")


@pytest.fixture
def executor(store, workspace):
    return TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)


@pytest.fixture
def client(store, executor, workspace, monkeypatch):
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    active = ActiveProject()
    active.set(str(workspace))

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    with TestClient(create_app(store, executor, active)) as c:
        yield c


@pytest.fixture
def session_id(client) -> str:
    return client.post("/sessions", json={}).json()["id"]


class TestUpload:
    def test_stores_both_files_next_to_the_db(self, client, store, session_id):
        reply = client.post(f"/sessions/{session_id}/images", json=upload())
        assert reply.status_code == 200, reply.text
        image = reply.json()["image"]
        assert image["width"] == 1568 and image["height"] == 1176
        assert reply.json()["pending"] == [image]
        folder = store.db_path.parent / "images" / session_id
        assert (folder / f"{image['id']}.jpg").read_bytes() == JPEG
        assert (folder / f"{image['id']}.thumb.jpg").read_bytes() == THUMB

    @pytest.mark.parametrize(
        "body, why",
        [
            (upload(data=PNG), "不是 JPEG"),
            (upload(thumb=PNG), "不是 JPEG"),
            (upload(width=0), "尺寸"),
            (upload(height=99999), "尺寸"),
            ({**upload(), "data": "不是base64!!"}, "base64"),
            (upload(data=b"\xff\xd8\xff" + b"\x00" * (MAX_IMAGE_BYTES + 1)), "太大"),
        ],
    )
    def test_rejects_what_is_not_a_reasonable_jpeg(self, client, store, session_id, body, why):
        reply = client.post(f"/sessions/{session_id}/images", json=body)
        assert reply.status_code == 422
        assert why in reply.json()["detail"]
        assert store.pending_images(session_id) == []

    def test_at_most_four_pending(self, client, session_id):
        for _ in range(4):
            assert client.post(f"/sessions/{session_id}/images", json=upload()).status_code == 200
        reply = client.post(f"/sessions/{session_id}/images", json=upload())
        assert reply.status_code == 409
        assert "4" in reply.json()["detail"]

    def test_unknown_session(self, client):
        assert client.post("/sessions/nope/images", json=upload()).status_code == 404

    def test_publishes_the_pending_list(self, client, executor, session_id):
        seen: list[Any] = []
        original = executor.bus.publish
        executor.bus.publish = lambda type_, data: (seen.append((type_, data)), original(type_, data))
        image = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        assert (EVENT_IMAGES, {"session_id": session_id, "images": [image]}) in seen


class TestDiscardAndFetch:
    def test_discard_deletes_the_files(self, client, store, session_id):
        image = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        reply = client.delete(f"/sessions/{session_id}/images/{image['id']}")
        assert reply.status_code == 200
        assert reply.json()["pending"] == []
        assert not (store.db_path.parent / "images" / session_id / f"{image['id']}.jpg").exists()
        # 再点一次（另一台设备同时点了）也不报错
        assert client.delete(f"/sessions/{session_id}/images/{image['id']}").status_code == 200

    def test_fetch_thumb_and_full(self, client, session_id):
        image = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        thumb = client.get(f"/sessions/{session_id}/images/{image['id']}").json()
        assert base64.b64decode(thumb["data"]) == THUMB and thumb["variant"] == "thumb"
        full = client.get(f"/sessions/{session_id}/images/{image['id']}?variant=full").json()
        assert base64.b64decode(full["data"]) == JPEG and full["width"] == 1568

    def test_fetch_is_scoped_to_the_session(self, client, session_id):
        other = client.post("/sessions", json={}).json()["id"]
        image = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        assert client.get(f"/sessions/{other}/images/{image['id']}").status_code == 404

    def test_path_tricks_are_404_not_files(self, client, session_id):
        assert client.get(f"/sessions/{session_id}/images/..%2Ftasks").status_code == 404


class TestDispatchAttaches:
    def test_attach_images_takes_all_pending(self, client, store, session_id):
        a = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        b = client.post(f"/sessions/{session_id}/images", json=upload(width=10, height=20)).json()["image"]
        reply = client.post(
            "/tasks",
            json={"instruction": "看看这两张图", "session_id": session_id, "attach_images": True},
        ).json()
        assert reply["images"] == [a, b]
        assert store.pending_images(session_id) == []
        assert [i.id for i in store.task_images(reply["task_id"])] == [a["id"], b["id"]]
        # 发出去的不让删
        assert client.delete(f"/sessions/{session_id}/images/{a['id']}").status_code == 409
        # 但还取得到（transcript 里回看）
        assert client.get(f"/sessions/{session_id}/images/{a['id']}").status_code == 200

    def test_without_the_flag_images_stay_pending(self, client, store, session_id):
        """老网关不带 attach_images：图留着等下一句（App 那边托盘也还在）。"""
        client.post(f"/sessions/{session_id}/images", json=upload())
        reply = client.post("/tasks", json={"instruction": "别的事", "session_id": session_id}).json()
        assert reply["images"] == []
        assert len(store.pending_images(session_id)) == 1

    def test_listing_pending(self, client, session_id):
        image = client.post(f"/sessions/{session_id}/images", json=upload()).json()["image"]
        assert client.get(f"/sessions/{session_id}/images").json()["pending"] == [image]


class TestStore:
    def test_old_db_gets_the_table(self, tmp_path):
        """老库（没有 session_images）开一次就补上，原有数据不动。"""
        path = tmp_path / "tasks.db"
        TaskStore(path).close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE session_images")
        conn.commit()
        conn.close()
        reopened = TaskStore(path)
        session = reopened.create_session("/proj")
        reopened.add_pending_image(session.id, "img1", 10, 10, 100)
        assert [i.id for i in reopened.pending_images(session.id)] == ["img1"]


def _stored(tmp_path, image_id="img1") -> StoredImage:
    path = tmp_path / f"{image_id}.jpg"
    path.write_bytes(JPEG)
    return StoredImage(id=image_id, session_id="s1", width=4, height=3, path=path)


class TestContentBlocks:
    def test_text_then_images(self, tmp_path):
        blocks, missing = content_blocks("看图", [_stored(tmp_path)])
        assert blocks[0] == {"type": "text", "text": "看图"}
        assert blocks[1]["type"] == "image"
        assert blocks[1]["source"]["media_type"] == "image/jpeg"
        assert base64.b64decode(blocks[1]["source"]["data"]) == JPEG
        assert missing == []

    def test_missing_file_is_skipped(self, tmp_path):
        gone = StoredImage(id="gone", session_id="s1", width=1, height=1, path=tmp_path / "x.jpg")
        blocks, missing = content_blocks("看图", [gone])
        assert len(blocks) == 1 and missing == ["gone"]


class TestRunnerSendsImages:
    """runner 有图时发 stream-json 用户消息；transcript 只记 id 和尺寸。"""

    @staticmethod
    def _fake_client(monkeypatch):
        import claude_agent_sdk
        from claude_agent_sdk.types import ResultMessage

        seen: dict[str, Any] = {"queries": []}

        class _FakeClient:
            def __init__(self, options):
                pass

            async def connect(self):
                pass

            async def query(self, prompt):
                if isinstance(prompt, str):
                    seen["queries"].append(prompt)
                else:
                    seen["queries"].append([msg async for msg in prompt])

            async def interrupt(self):
                pass

            async def disconnect(self):
                pass

            async def receive_response(self):
                yield ResultMessage(
                    subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                    num_turns=1, session_id="sess", result="好",
                )

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)
        return seen

    async def _run(self, tmp_path, monkeypatch, images):
        from task_server.runner import run_task

        seen = self._fake_client(monkeypatch)
        events: list[tuple[str, dict]] = []

        async def decide(_request):
            return Decision(allow=True)

        await run_task(
            "这张图里是什么",
            ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,)),
            decide=decide,
            on_event=lambda kind, payload: events.append((kind, payload)),
            images=images,
        )
        return seen, events

    async def test_images_go_as_content_blocks(self, tmp_path, monkeypatch):
        seen, events = await self._run(tmp_path, monkeypatch, [_stored(tmp_path)])
        [messages] = seen["queries"]
        [message] = messages
        assert message["type"] == "user"
        content = message["message"]["content"]
        assert content[0] == {"type": "text", "text": "这张图里是什么"}
        assert content[1]["type"] == "image"
        instruction = dict(events)["user_instruction"]
        assert instruction == {"text": "这张图里是什么", "images": [{"id": "img1", "width": 4, "height": 3}]}
        # transcript 里绝不带字节
        assert b64(JPEG) not in repr(events)

    async def test_without_images_it_is_a_plain_string(self, tmp_path, monkeypatch):
        seen, events = await self._run(tmp_path, monkeypatch, None)
        assert seen["queries"] == ["这张图里是什么"]
        assert dict(events)["user_instruction"] == {"text": "这张图里是什么"}

