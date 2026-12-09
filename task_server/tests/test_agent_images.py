# SPDX-License-Identifier: AGPL-3.0-only
"""agent 发图给用户（2026-11-01 下半篇，``docs/2026-11-01-发图片.md``）。

- 认图 / 剥元数据 / 读方向（纯字节，不起子进程）
- 转换（真的调 sips：只在 Mac 上跑，没有 sips 就跳过）
- 自动发图的规则：Read 一张图、这一轮新生成的图、去重、上限、非图片 / 老文件 / 目录外 / 符号链接
- 显式工具：成功、出错、重复
- runner：挂上 MCP 工具、放行只这一个、自动发图排在工具结果后面
- store / API：agent 的图不进托盘、不喂回模型、按会话取得到、老库补列、事件落库
"""

from __future__ import annotations

import asyncio
import base64
import os
import sqlite3
import struct
import time
import zlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from task_server import agent_images as ai
from task_server.agent_images import (
    TOOL_FULL_NAME,
    AgentImageSender,
    exif_orientation,
    handle_tool_call,
    jpeg_size,
    sniff_image,
    strip_metadata,
)
from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor
from task_server.images import ImageRejected, StoredImage
from task_server.policy import ExecutionPolicy
from task_server.runner import Decision
from task_server.store import TaskStore

needs_sips = pytest.mark.skipif(ai.sips_path() is None, reason="没有 sips（不是 Mac）")


def png_bytes(width: int, height: int, rgb=(200, 30, 30)) -> bytes:
    """一张纯色 PNG（不靠图像库）。"""
    row = b"\x00" + bytes(rgb) * width
    raw = zlib.compress(row * height)

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def exif_app1(orientation: int, extra: bytes = b"") -> bytes:
    """一段 APP1（Exif）：只有方向一个标签，``extra`` 塞在后面冒充 GPS / 机型。"""
    ifd = struct.pack("<H", 1) + struct.pack("<HHIHH", 0x0112, 3, 1, orientation, 0) + struct.pack("<I", 0)
    tiff = b"II*\x00" + struct.pack("<I", 8) + ifd + extra
    body = b"Exif\x00\x00" + tiff
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def fake_jpeg(width=40, height=30, *, orientation=1, comment=b"") -> bytes:
    """结构完整、能被我们自己的解析器走一遍的 JPEG（不是能解码的图）。"""
    soi = b"\xff\xd8"
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    app1 = exif_app1(orientation, b"iPhone 15 GPS") if orientation != 1 or comment else b""
    com = (b"\xff\xfe" + struct.pack(">H", len(comment) + 2) + comment) if comment else b""
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    sos = b"\xff\xda" + struct.pack(">HB", 8, 1) + b"\x01\x00\x00\x3f\x00"
    return soi + app0 + app1 + com + sof + sos + b"\x12\x34\x56" + b"\xff\xd9"


# ── 纯字节 ────────────────────────────────────────────────


class TestBytes:
    @pytest.mark.parametrize(
        "head,kind",
        [
            (b"\x89PNG\r\n\x1a\n....", "png"),
            (b"\xff\xd8\xff\xe0....", "jpeg"),
            (b"GIF89a....", "gif"),
            (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "webp"),
            (b"\x00\x00\x00\x18ftypheic\x00\x00", "heic"),
            (b"hello, I am text", None),
            (b"", None),
        ],
    )
    def test_sniff(self, head, kind):
        assert sniff_image(head) == kind

    def test_size_and_orientation(self):
        data = fake_jpeg(40, 30, orientation=6)
        assert jpeg_size(data) == (40, 30)
        assert exif_orientation(data) == 6
        assert exif_orientation(fake_jpeg()) == 1

    def test_strip_drops_exif_and_comments_keeps_the_rest(self):
        data = fake_jpeg(orientation=6, comment=b"secret")
        stripped = strip_metadata(data)
        assert b"Exif" not in stripped and b"iPhone" not in stripped and b"secret" not in stripped
        assert b"JFIF" in stripped  # APP0 留着
        assert jpeg_size(stripped) == (40, 30)
        assert stripped.endswith(b"\x12\x34\x56\xff\xd9")  # 压缩数据原样

    def test_strip_leaves_garbage_alone(self):
        assert strip_metadata(b"not a jpeg") == b"not a jpeg"


# ── 转换（真 sips）────────────────────────────────────────


@needs_sips
class TestConvert:
    def test_png_is_downscaled_to_jpeg_with_thumb(self, tmp_path):
        src = tmp_path / "wide.png"
        src.write_bytes(png_bytes(3000, 1000))
        out = ai.convert_image(src)
        assert out.width == 1568 and out.height in (522, 523)
        assert out.full.startswith(b"\xff\xd8\xff") and out.thumb.startswith(b"\xff\xd8\xff")
        tw, th = jpeg_size(out.thumb)
        assert max(tw, th) <= 320

    def test_small_image_is_not_upscaled(self, tmp_path):
        src = tmp_path / "small.png"
        src.write_bytes(png_bytes(200, 100))
        out = ai.convert_image(src)
        assert (out.width, out.height) == (200, 100)

    def test_exif_is_gone_and_orientation_applied(self, tmp_path):
        """sips 会把 EXIF 原样带过去（GPS、机型、方向标签都在）：转完必须剥掉、像素转正。"""
        plain = tmp_path / "plain.png"
        plain.write_bytes(png_bytes(300, 100))
        base = ai.convert_image(plain).full
        # 往一张真 JPEG 里插一段方向 = 6（顺时针 90°）的 EXIF，外加冒充的机型
        tagged = base[:2] + exif_app1(6, b"iPhone 15 GPS 31.2N") + base[2:]
        src = tmp_path / "rotated.jpg"
        src.write_bytes(tagged)
        assert exif_orientation(tagged) == 6
        out = ai.convert_image(src)
        assert (out.width, out.height) == (100, 300)  # 300×100 的像素，按方向 6 转正
        assert b"Exif" not in out.full and b"iPhone" not in out.full
        assert b"Exif" not in out.thumb

    def test_not_an_image(self, tmp_path):
        src = tmp_path / "fake.png"
        src.write_bytes(b"\x89PNG\r\n\x1a\n" + b"garbage" * 10)
        with pytest.raises(ImageRejected):
            ai.convert_image(src)


# ── 自动发图的规则 ────────────────────────────────────────


class _Sink:
    def __init__(self):
        self.saved: list[tuple[int, int]] = []

    def __call__(self, full: bytes, thumb: bytes, width: int, height: int) -> StoredImage:
        self.saved.append((width, height))
        return StoredImage(id=f"a{len(self.saved)}", session_id="s1", width=width, height=height,
                           path=Path("/nonexistent"))


@pytest.fixture
def fake_convert(monkeypatch):
    """规则测试不起 sips：转换换成直接回一张假图。"""
    calls: list[Path] = []

    def convert(path: Path) -> ai.ConvertedImage:
        calls.append(path)
        return ai.ConvertedImage(full=b"\xff\xd8\xff" + b"0" * 10, thumb=b"\xff\xd8\xff", width=64, height=48)

    monkeypatch.setattr(ai, "convert_image", convert)
    return calls


def make_sender(root: Path, events: list, *, limit=ai.MAX_AGENT_IMAGES_PER_TASK, **kw) -> AgentImageSender:
    return AgentImageSender(
        sink=_Sink(),
        on_event=lambda kind, payload: events.append((kind, payload)),
        allowed_roots=(root.resolve(),),
        workdir=root,
        limit=limit,
        **kw,
    )


def old(path: Path) -> Path:
    stamp = time.time() - 3600
    os.utime(path, (stamp, stamp))
    return path


class TestCandidates:
    def test_which_inputs_count(self, tmp_path):
        sender = make_sender(tmp_path, [])
        # 绝对路径按这个系统的写法造（Windows 上 /x/a.PNG 不带盘符，不算绝对路径）。
        absolute = tmp_path / "x" / "a.PNG"
        assert sender.candidates("Read", {"file_path": str(absolute)}) == [(absolute, False)]
        assert sender.candidates("Read", {"file_path": str(absolute.with_suffix(".py"))}) == []
        assert sender.candidates("Write", {"file_path": "out/chart.webp"}) == [
            (tmp_path / "out/chart.webp", True)
        ]
        found = sender.candidates(
            "Bash", {"command": "screencapture -x shot.png && magick a.jpg --out=b.heic > log.txt"}
        )
        assert [p.name for p, _ in found] == ["shot.png", "a.jpg", "b.heic"]
        assert all(check for _, check in found)
        # 通配、网址、非图片都不算
        assert sender.candidates("Bash", {"command": "ls *.png; curl https://x.com/a.png"}) == []
        assert sender.candidates("Edit", {"file_path": "/x/a.png"}) == []
        # 引号没配对也不炸
        assert [p.name for p, _ in sender.candidates("Bash", {"command": "echo 'x a.png"})] == ["a.png"]


class TestAutoSend:
    async def test_read_an_old_image_is_sent(self, tmp_path, fake_convert):
        events: list = []
        img = tmp_path / "diagram.png"
        img.write_bytes(png_bytes(4, 4))
        old(img)
        sender = make_sender(tmp_path, events)
        await sender.after_tool("Read", {"file_path": str(img)})
        [(kind, payload)] = events
        assert kind == "agent_image"
        assert payload["images"] == [{"id": "a1", "width": 64, "height": 48}]
        assert payload["name"] == "diagram.png" and payload["caption"] == "" and payload["origin"] == "auto"

    async def test_bash_needs_a_fresh_file(self, tmp_path, fake_convert):
        events: list = []
        stale = tmp_path / "stale.png"
        stale.write_bytes(png_bytes(4, 4))
        old(stale)
        fresh = tmp_path / "shot.png"
        fresh.write_bytes(png_bytes(4, 4))
        sender = make_sender(tmp_path, events)
        await sender.after_tool("Bash", {"command": "open stale.png; screencapture -x shot.png"})
        assert [p["name"] for _, p in events] == ["shot.png"]

    async def test_dedupe_and_cap(self, tmp_path, fake_convert):
        events: list = []
        sender = make_sender(tmp_path, events, limit=2)
        paths = []
        for name in ("a.png", "b.png", "c.png"):
            path = tmp_path / name
            path.write_bytes(png_bytes(4, 4))
            paths.append(path)
        await sender.after_tool("Read", {"file_path": str(paths[0])})
        await sender.after_tool("Read", {"file_path": str(paths[0])})  # 同一个文件：不再发
        await sender.after_tool("Read", {"file_path": str(paths[1])})
        await sender.after_tool("Read", {"file_path": str(paths[2])})  # 到上限
        assert [p["name"] for _, p in events] == ["a.png", "b.png"]
        assert len(fake_convert) == 2

    async def test_rewritten_file_counts_again(self, tmp_path, fake_convert):
        """同一个路径被重新截了一张（大小 / 修改时间变了）：是新图。"""
        events: list = []
        sender = make_sender(tmp_path, events)
        path = tmp_path / "shot.png"
        path.write_bytes(png_bytes(4, 4))
        await sender.after_tool("Bash", {"command": "screencapture shot.png"})
        path.write_bytes(png_bytes(8, 8))
        await sender.after_tool("Bash", {"command": "screencapture shot.png"})
        assert len(events) == 2

    async def test_rejections(self, tmp_path, fake_convert, monkeypatch):
        # pytest 的 tmp_path 本身就在系统临时目录下：这里把「临时目录也能发」关掉
        monkeypatch.setattr(ai, "temp_roots", lambda: ())
        events: list = []
        outside = tmp_path / "outside"
        outside.mkdir()
        root = tmp_path / "root"
        root.mkdir()
        secret = outside / "secret.png"
        secret.write_bytes(png_bytes(4, 4))
        (root / "link.png").symlink_to(secret)  # 符号链接指出去
        (root / "notes.png").write_text("I am text")  # 扩展名骗人
        (root / "dir.png").mkdir()  # 目录
        big = root / "huge.png"
        with big.open("wb") as fh:  # 稀疏文件，不占盘
            fh.write(b"\x89PNG\r\n\x1a\n")
            fh.truncate(ai.MAX_SOURCE_BYTES + 1)
        (root / ".env.png").write_bytes(png_bytes(4, 4))
        sender = make_sender(root, events, is_sensitive=lambda p: p.endswith(".env.png"))
        for name in ("link.png", "notes.png", "dir.png", "huge.png", "missing.png", ".env.png"):
            await sender.after_tool("Read", {"file_path": str(root / name)})
        await sender.after_tool("Read", {"file_path": str(secret)})
        assert events == [] and fake_convert == []
        with pytest.raises(ImageRejected, match="允许的目录"):
            await sender.send(secret)
        with pytest.raises(ImageRejected, match="不是图片"):
            await sender.send(root / "notes.png")

    async def test_temp_dir_is_allowed(self, tmp_path, fake_convert, monkeypatch):
        """agent 爱把截图丢在 /tmp：系统临时目录也算能发的地方。"""
        tmp_root = tmp_path / "systmp"
        tmp_root.mkdir()
        monkeypatch.setattr(ai, "temp_roots", lambda: (tmp_root.resolve(),))
        shot = tmp_root / "s.png"
        shot.write_bytes(png_bytes(4, 4))
        events: list = []
        sender = make_sender(tmp_path / "nowhere", events)
        (tmp_path / "nowhere").mkdir()
        await sender.after_tool("Bash", {"command": f"screencapture {shot}"})
        assert len(events) == 1

    async def test_convert_failure_does_not_burn_a_slot(self, tmp_path, monkeypatch):
        def broken(_path):
            raise ImageRejected("图片转换失败")

        monkeypatch.setattr(ai, "convert_image", broken)
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes(4, 4))
        events: list = []
        sender = make_sender(tmp_path, events)
        await sender.after_tool("Read", {"file_path": str(path)})
        assert sender.sent == 0 and events == []


class TestTool:
    async def test_success_with_caption(self, tmp_path, fake_convert):
        events: list = []
        path = tmp_path / "chart.png"
        path.write_bytes(png_bytes(4, 4))
        old(path)  # 显式发的不看修改时间
        sender = make_sender(tmp_path, events)
        result = await handle_tool_call(sender, {"path": "chart.png", "caption": "  这周的曲线 "})
        assert "is_error" not in result
        assert "已发给用户" in result["content"][0]["text"]
        [(_, payload)] = events
        assert payload["caption"] == "这周的曲线" and payload["origin"] == "tool"

    async def test_errors_are_readable(self, tmp_path, fake_convert):
        sender = make_sender(tmp_path, [])
        result = await handle_tool_call(sender, {})
        assert result["is_error"] is True
        result = await handle_tool_call(sender, {"path": str(tmp_path / "nope.png")})
        assert result["is_error"] is True and "不存在" in result["content"][0]["text"]

    async def test_already_sent_is_not_an_error(self, tmp_path, fake_convert):
        events: list = []
        path = tmp_path / "a.png"
        path.write_bytes(png_bytes(4, 4))
        sender = make_sender(tmp_path, events)
        await sender.after_tool("Read", {"file_path": str(path)})
        result = await handle_tool_call(sender, {"path": str(path), "caption": "看这个"})
        assert "is_error" not in result and "已经发给用户" in result["content"][0]["text"]
        assert len(events) == 1

    async def test_through_the_sdk_mcp_router(self, tmp_path, fake_convert):
        """走一遍 SDK 自己转 MCP 请求的那条路（CLI 发来的 JSON-RPC → 我们的工具）：
        工具列得出来、调得通、缺参数被 SDK 按 schema 拦下。用的是 SDK 的内部类，
        升级 SDK 后它变了就跳过——这条只是为了钉住 0.2.152 上的接线。"""
        try:
            from claude_agent_sdk._internal.query import Query

            query = Query(transport=None, is_streaming_mode=True, can_use_tool=None,
                          sdk_mcp_servers={ai.TOOL_SERVER_NAME: ai.build_image_tool(
                              make_sender(tmp_path, events := []))["instance"]})
            route = query._handle_sdk_mcp_request
        except (ImportError, TypeError, AttributeError):
            pytest.skip("SDK 内部接口变了")
        (tmp_path / "a.png").write_bytes(png_bytes(4, 4))
        await route(ai.TOOL_SERVER_NAME, {
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}},
        })
        listed = await route(ai.TOOL_SERVER_NAME, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert [t["name"] for t in listed["result"]["tools"]] == [ai.TOOL_NAME]
        called = await route(ai.TOOL_SERVER_NAME, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": ai.TOOL_NAME, "arguments": {"path": "a.png", "caption": "看"}},
        })
        assert called["result"]["isError"] is False and len(events) == 1
        bad = await route(ai.TOOL_SERVER_NAME, {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": ai.TOOL_NAME, "arguments": {}},
        })
        assert bad["result"]["isError"] is True and len(events) == 1

    def test_builds_an_sdk_server(self, tmp_path):
        config = ai.build_image_tool(make_sender(tmp_path, []))
        assert config["type"] == "sdk" and config["name"] == ai.TOOL_SERVER_NAME
        assert TOOL_FULL_NAME == "mcp__speech2agent__send_image_to_user"


# ── runner ───────────────────────────────────────────────


class TestRunner:
    @staticmethod
    def _fake_client(monkeypatch, image: Path | None):
        import claude_agent_sdk
        from claude_agent_sdk.types import (
            AssistantMessage,
            ResultMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        seen: dict[str, Any] = {}

        class _FakeClient:
            def __init__(self, options):
                seen["options"] = options

            async def connect(self):
                pass

            async def query(self, prompt):
                pass

            async def interrupt(self):
                pass

            async def disconnect(self):
                pass

            async def receive_response(self):
                if image is not None:
                    yield AssistantMessage(
                        content=[ToolUseBlock(id="t1", name="Read", input={"file_path": str(image)})],
                        model="m",
                    )
                    yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="(image)")])
                yield ResultMessage(
                    subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
                    num_turns=1, session_id="sess", result="好",
                )

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", _FakeClient)
        return seen

    async def _run(self, tmp_path, monkeypatch, *, sink, image=None):
        from task_server.runner import run_task

        seen = self._fake_client(monkeypatch, image)
        events: list[tuple[str, dict]] = []

        async def decide(_request):
            return Decision(allow=True)

        await run_task(
            "截个图给我看",
            ExecutionPolicy(workdir=tmp_path, allowed_dirs=(tmp_path,)),
            decide=decide,
            on_event=lambda kind, payload: events.append((kind, payload)),
            agent_images=sink,
        )
        return seen, events

    async def test_tool_is_wired_and_only_it_is_allowed(self, tmp_path, monkeypatch):
        seen, _ = await self._run(tmp_path, monkeypatch, sink=_Sink())
        options = seen["options"]
        assert set(options.mcp_servers) == {ai.TOOL_SERVER_NAME}
        assert options.mcp_servers[ai.TOOL_SERVER_NAME]["type"] == "sdk"
        policy = ExecutionPolicy(workdir=tmp_path)
        assert options.allowed_tools == [*policy.allowed_tools, TOOL_FULL_NAME]
        assert TOOL_FULL_NAME in options.system_prompt["append"]
        assert "看不到这台 Mac 的屏幕" in options.system_prompt["append"]

    async def test_without_a_sink_nothing_changes(self, tmp_path, monkeypatch):
        seen, _ = await self._run(tmp_path, monkeypatch, sink=None)
        options = seen["options"]
        assert options.mcp_servers == {}
        assert TOOL_FULL_NAME not in options.allowed_tools
        assert TOOL_FULL_NAME not in options.system_prompt["append"]

    async def test_read_image_is_sent_after_the_tool_result(self, tmp_path, monkeypatch, fake_convert):
        image = tmp_path / "ui.png"
        image.write_bytes(png_bytes(4, 4))
        _, events = await self._run(tmp_path, monkeypatch, sink=_Sink(), image=image)
        kinds = [k for k, _ in events]
        assert kinds.index("tool_result") < kinds.index("agent_image") < kinds.index("result")
        payload = dict(events)["agent_image"]
        assert payload["images"][0]["id"] == "a1"
        assert "base64" not in repr(payload)

    async def test_permission_bridge_lets_the_tool_through_without_asking(self):
        from claude_agent_sdk.types import PermissionResultAllow

        from task_server.runner import _PermissionBridge

        asked: list = []

        async def decide(request):
            asked.append(request)
            return Decision(allow=False)

        bridge = _PermissionBridge(decide, None)
        result = await bridge(TOOL_FULL_NAME, {"path": "a.png"}, None)
        assert isinstance(result, PermissionResultAllow) and asked == []
        # 别的 MCP 工具照常问
        await bridge("mcp__other__thing", {}, None)
        assert len(asked) == 1


# ── store / API ──────────────────────────────────────────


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


class TestStoreAndApi:
    def _task(self, client) -> tuple[str, str]:
        session_id = client.post("/sessions", json={}).json()["id"]
        task_id = client.post("/tasks", json={"instruction": "画个图", "session_id": session_id}).json()["task_id"]
        return session_id, task_id

    def test_executor_sink_stores_an_agent_image(self, client, store, executor):
        session_id, task_id = self._task(client)
        sink = executor._agent_image_sink(store.get(task_id))
        stored = sink(b"\xff\xd8\xff" + b"full", b"\xff\xd8\xff" + b"th", 640, 480)
        root = store.images_dir / session_id
        assert (root / f"{stored.id}.jpg").exists() and (root / f"{stored.id}.thumb.jpg").exists()
        # 不进托盘、不当成用户的图喂回模型
        assert store.pending_images(session_id) == []
        assert store.task_images(task_id) == []
        assert client.get(f"/sessions/{session_id}/images").json()["pending"] == []
        # 按会话取得到（transcript 里的缩略图、点开看大图）
        body = client.get(f"/sessions/{session_id}/images/{stored.id}?variant=full").json()
        assert base64.b64decode(body["data"]) == b"\xff\xd8\xff" + b"full"
        assert (body["width"], body["height"]) == (640, 480)
        # 别的会话取不到；也删不掉
        other = client.post("/sessions", json={}).json()["id"]
        assert client.get(f"/sessions/{other}/images/{stored.id}").status_code == 404
        assert client.delete(f"/sessions/{session_id}/images/{stored.id}").status_code == 409

    def test_pending_limit_ignores_agent_images(self, client, store, executor):
        session_id, task_id = self._task(client)
        sink = executor._agent_image_sink(store.get(task_id))
        for _ in range(5):
            sink(b"\xff\xd8\xff", b"\xff\xd8\xff", 1, 1)
        store.add_pending_image(session_id, "u1", 1, 1, 1)
        assert [i.id for i in store.pending_images(session_id)] == ["u1"]

    def test_no_sink_on_a_memory_db(self):
        mem_store = TaskStore(":memory:")
        mem = TaskExecutor(mem_store, allowed_dirs=[Path("/")], timeout_seconds=5)
        session = mem_store.create_session("/proj")
        task = mem_store.create("x", "/proj", "app", session_id=session.id)
        assert mem._agent_image_sink(task) is None

    def test_event_is_persisted_in_the_transcript(self, client, store, executor):
        session_id, task_id = self._task(client)
        task = store.get(task_id)
        payload = {"images": [{"id": "abc", "width": 3, "height": 2}], "caption": "看", "name": "x.png",
                   "origin": "tool"}
        executor._record(task, "agent_image", payload)
        events = client.get(f"/sessions/{session_id}/transcript").json()["events"]
        assert next(e for e in events if e["kind"] == "agent_image")["payload"] == payload

    def test_old_image_table_gets_the_source_column(self, tmp_path):
        """上一轮的库：session_images 已经有了，但没有 source 列。"""
        path = tmp_path / "tasks.db"
        TaskStore(path).close()
        conn = sqlite3.connect(path)
        conn.execute("DROP TABLE session_images")
        conn.execute(
            "CREATE TABLE session_images (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, task_id TEXT,"
            " width INTEGER NOT NULL, height INTEGER NOT NULL, bytes INTEGER NOT NULL,"
            " created_at TEXT NOT NULL, attached_at TEXT)"
        )
        conn.execute(
            "INSERT INTO session_images VALUES ('old1', 's1', NULL, 1, 1, 1, '2026-11-01T00:00:00', NULL)"
        )
        conn.commit()
        conn.close()
        reopened = TaskStore(path)
        assert [i.id for i in reopened.pending_images("s1")] == ["old1"]

