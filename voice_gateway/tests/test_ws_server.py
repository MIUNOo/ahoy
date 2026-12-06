# SPDX-License-Identifier: AGPL-3.0-only
"""WebSocket 接入层测试：握手鉴权、帧翻译、字幕回推。

绝大多数用例用假的 ServerConnection 驱动，不开真 socket —— 只管 WS 帧 ↔
TransportEvent 的翻译。末尾的 :class:`TestServerRoundTrip` 反过来起一个真实
服务端、用真实客户端连上去跑一遍，把 websockets 自己的收发路径也带上：
假对象再像，也证明不了 `serve()` 那条路能通。

会话编排本身（打断、定稿、回复）在 test_session.py 里。
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
import websockets
from structlog.testing import capture_logs
from websockets.asyncio.server import serve

from voice_gateway import ws_server
from voice_gateway.asr import AsrFatalError, AsrHealth, Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.transport import AudioIn, DtmfIn, TalkEnd, TalkStart
from voice_gateway.notifier import ReportBroker
from voice_gateway.taskclient import (
    AgentSession,
    PendingAnnouncement,
    ServerEvent,
    TaskServerError,
)
from voice_gateway.ws_server import (
    AppClient,
    EventHub,
    WsConnection,
    WsProtocolError,
    WsUnauthorized,
    WsTransport,
    _handle,
    _notifiers,
    _parse_args,
    _text_frame,
)


class FakeServerConn:
    """够 WsConnection / WsTransport 用的最小 ServerConnection。

    incoming 里放 str / bytes；再放一个 CLOSE 哨兵表示对端关连接。
    """

    CLOSE = object()

    def __init__(self, incoming: list | None = None) -> None:
        self._incoming = list(incoming or [])
        self.sent: list[str | bytes] = []
        self.closed = False
        self.close_args: tuple | None = None
        self.remote_address = ("10.0.0.9", 55123)

    async def recv(self):
        if not self._incoming:
            raise websockets.ConnectionClosedOK(None, None)
        item = self._incoming.pop(0)
        if item is self.CLOSE:
            raise websockets.ConnectionClosedOK(None, None)
        return item

    async def __aiter__(self):
        while self._incoming:
            item = self._incoming.pop(0)
            if item is self.CLOSE:
                return
            yield item

    async def send(self, data):
        if self.closed:
            raise websockets.ConnectionClosedOK(None, None)
        self.sent.append(data)

    async def close(self, code=1000, reason=""):
        self.closed = True
        self.close_args = (code, reason)

    @property
    def text_frames(self) -> list[dict]:
        return [json.loads(m) for m in self.sent if isinstance(m, str)]

    @property
    def binary_frames(self) -> list[bytes]:
        return [m for m in self.sent if isinstance(m, bytes)]


def _hello(
    token: str | None = None,
    device_token: str | None = None,
    platform: object = None,
) -> str:
    msg: dict = {"type": "hello"}
    if token is not None:
        msg["token"] = token
    if device_token is not None:
        msg["device_token"] = device_token
    if platform is not None:
        msg["platform"] = platform
    return json.dumps(msg)


async def _drain(fake: FakeServerConn) -> list:
    transport = WsTransport(WsConnection(fake))
    return [event async for event in transport.events()]


class TestTextFrame:
    def test_carries_type_and_fields(self):
        assert json.loads(_text_frame("say_start", text="在")) == {
            "type": "say_start",
            "text": "在",
        }

    def test_keeps_chinese_readable(self):
        assert "在" in _text_frame("say_start", text="在")


class TestHandshake:
    async def test_accepts_matching_token(self):
        conn = WsConnection(FakeServerConn([_hello(token="secret")]))
        await conn.handshake("secret")  # 不抛即通过

    async def test_rejects_wrong_token(self):
        conn = WsConnection(FakeServerConn([_hello(token="nope")]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("secret")

    async def test_rejects_missing_token_when_one_is_required(self):
        conn = WsConnection(FakeServerConn([_hello()]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("secret")

    async def test_empty_expected_token_skips_the_check(self):
        conn = WsConnection(FakeServerConn([_hello()]))
        await conn.handshake("")  # 本机联调：不校验

    async def test_captures_device_token(self):
        conn = WsConnection(FakeServerConn([_hello(token="s", device_token="apns-abc")]))
        await conn.handshake("s")
        assert conn.device_token == "apns-abc"

    async def test_blank_device_token_becomes_none(self):
        conn = WsConnection(FakeServerConn([_hello(token="s", device_token="")]))
        await conn.handshake("s")
        assert conn.device_token is None

    async def test_wrong_token_is_its_own_kind_of_failure(self):
        """客户端据此停止重试，所以它得和「帧格式不对」分得开。"""
        conn = WsConnection(FakeServerConn([_hello(token="nope")]))
        with pytest.raises(WsUnauthorized):
            await conn.handshake("secret")

    async def test_a_malformed_hello_is_not_unauthorized(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "talk_start"})]))
        with pytest.raises(WsProtocolError) as info:
            await conn.handshake("secret")
        assert not isinstance(info.value, WsUnauthorized)

    async def test_captures_platform(self):
        conn = WsConnection(FakeServerConn([_hello(token="s", platform="ios")]))
        await conn.handshake("s")
        assert conn.platform == "ios"

    async def test_platform_is_lowercased(self):
        conn = WsConnection(FakeServerConn([_hello(platform="macOS")]))
        await conn.handshake("")
        assert conn.platform == "macos"

    async def test_old_clients_have_no_platform(self):
        conn = WsConnection(FakeServerConn([_hello()]))
        await conn.handshake("")
        assert conn.platform is None

    @pytest.mark.parametrize(
        "raw", ["", 42, "ios; rm -rf", "x" * 17, "ïos", ["ios"], {"a": 1}]
    )
    async def test_junk_platform_becomes_none(self, raw):
        conn = WsConnection(FakeServerConn([_hello(platform=raw)]))
        await conn.handshake("")
        assert conn.platform is None

    async def test_first_frame_must_be_hello(self):
        conn = WsConnection(FakeServerConn([json.dumps({"type": "talk_start"})]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("")

    async def test_binary_first_frame_is_rejected(self):
        conn = WsConnection(FakeServerConn([b"\x00\x01"]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("")

    async def test_garbage_json_is_rejected(self):
        conn = WsConnection(FakeServerConn(["{not json"]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("")

    async def test_closed_during_handshake_is_rejected(self):
        conn = WsConnection(FakeServerConn([]))
        with pytest.raises(WsProtocolError):
            await conn.handshake("")


class TestInboundTranslation:
    async def test_binary_is_rechunked_into_frames(self):
        # 500 字节 = 一整帧 + 180 余数；余数留在缓冲里
        fake = FakeServerConn([b"\x01" * 500])
        events = await _drain(fake)
        assert events == [AudioIn(b"\x01" * BYTES_PER_FRAME)]

    async def test_remainder_joins_the_next_binary_message(self):
        fake = FakeServerConn([b"\x01" * 180, b"\x02" * 180])
        events = await _drain(fake)
        assert len(events) == 1
        assert isinstance(events[0], AudioIn)
        assert len(events[0].pcm) == BYTES_PER_FRAME

    async def test_talk_start_maps_through(self):
        fake = FakeServerConn([json.dumps({"type": "talk_start"})])
        assert await _drain(fake) == [TalkStart()]

    async def test_talk_end_flushes_the_tail_then_ends_the_turn(self):
        fake = FakeServerConn([b"\x07" * 100, json.dumps({"type": "talk_end"})])
        events = await _drain(fake)
        assert isinstance(events[0], AudioIn)
        assert len(events[0].pcm) == BYTES_PER_FRAME  # 100 字节补齐到整帧
        assert events[0].pcm[:100] == b"\x07" * 100
        assert events[0].pcm[100:] == b"\x00" * (BYTES_PER_FRAME - 100)
        assert events[1] == TalkEnd()

    async def test_talk_end_without_a_tail_just_ends_the_turn(self):
        fake = FakeServerConn([json.dumps({"type": "talk_end"})])
        assert await _drain(fake) == [TalkEnd()]

    async def test_a_forced_talk_end_is_marked_for_discarding(self):
        """App 替用户松的手（切后台）：talk_end reason=forced → 这句丢（2026-10-01）。"""
        fake = FakeServerConn(
            [json.dumps({"type": "talk_end", "reason": "forced"}), json.dumps({"type": "talk_end"})]
        )
        assert await _drain(fake) == [TalkEnd(discard=True), TalkEnd(discard=False)]

    async def test_hotkey_becomes_a_dtmf_event(self):
        fake = FakeServerConn([json.dumps({"type": "hotkey", "key": "1"})])
        assert await _drain(fake) == [DtmfIn("1")]

    async def test_hotkey_without_a_key_is_dropped(self):
        fake = FakeServerConn([json.dumps({"type": "hotkey"})])
        assert await _drain(fake) == []

    async def test_bye_ends_the_stream(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "talk_start"}),
                json.dumps({"type": "bye"}),
                json.dumps({"type": "talk_start"}),  # bye 之后的不该再出现
            ]
        )
        assert await _drain(fake) == [TalkStart()]

    async def test_unknown_and_malformed_text_frames_are_ignored(self):
        fake = FakeServerConn(
            [
                "{bad json",
                json.dumps(["not", "an", "object"]),
                json.dumps({"type": "wat"}),
                json.dumps({"type": "talk_start"}),
            ]
        )
        assert await _drain(fake) == [TalkStart()]

    async def test_connection_close_ends_the_stream_cleanly(self):
        fake = FakeServerConn([json.dumps({"type": "talk_start"}), FakeServerConn.CLOSE])
        assert await _drain(fake) == [TalkStart()]


class TestOutbound:
    async def test_send_frame_goes_out_as_binary(self):
        fake = FakeServerConn()
        await WsConnection(fake).send_frame(b"\x11" * BYTES_PER_FRAME)
        assert fake.binary_frames == [b"\x11" * BYTES_PER_FRAME]

    async def test_send_text_goes_out_as_json(self):
        fake = FakeServerConn()
        await WsConnection(fake).send_text("say_end")
        assert fake.text_frames == [{"type": "say_end"}]

    async def test_send_after_close_is_swallowed(self):
        fake = FakeServerConn()
        fake.closed = True
        conn = WsConnection(fake)
        await conn.send_frame(b"\x00" * BYTES_PER_FRAME)  # 不该抛
        await conn.send_text("say_end")
        assert fake.sent == []

    async def test_hangup_closes_the_socket_once(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        await conn.hangup()
        await conn.hangup()
        assert fake.closed


class TestNotifiers:
    async def test_partial_and_final_transcripts_pick_the_right_type(self):
        fake = FakeServerConn()
        on_asr, _, _ = _notifiers(WsConnection(fake))
        await on_asr(Transcript(text="帮我看", definite=False))
        await on_asr(Transcript(text="帮我看日志", definite=True))
        assert fake.text_frames == [
            {"type": "asr_partial", "text": "帮我看"},
            {"type": "asr_final", "text": "帮我看日志"},
        ]

    async def test_say_start_and_end_bracket_the_reply(self):
        fake = FakeServerConn()
        _, on_say_start, on_say_end = _notifiers(WsConnection(fake))
        await on_say_start("这就去办")
        await on_say_end()
        assert fake.text_frames == [
            {"type": "say_start", "text": "这就去办"},
            {"type": "say_end"},
        ]


class TestServerRoundTrip:
    """起真实 WS 服务端 + 真实客户端跑一次往返。

    上面那些用例证明的是「翻译逻辑对」，这里证明的是「这条路真能通」：
    握手、二进制帧、文本帧、以及被拒的连接确实收到 error 再被关掉。
    """

    @staticmethod
    async def _serve(handler):
        server = await serve(handler, "127.0.0.1", 0)
        return server, f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"

    async def test_a_full_turn_over_a_real_socket(self):
        seen: list = []
        done = asyncio.Event()

        async def handler(ws):
            conn = WsConnection(ws)
            await conn.handshake("secret")
            on_asr, on_say_start, on_say_end = _notifiers(conn)
            async for event in WsTransport(conn).events():
                seen.append(event)
                if isinstance(event, TalkEnd):
                    # 假装 ASR 定了稿、TTS 念了一句：字幕帧和音频帧同路下发
                    await on_asr(Transcript(text="看下磁盘", definite=True))
                    await on_say_start("这就去办")
                    await conn.send_frame(b"\x55" * BYTES_PER_FRAME)
                    await on_say_end()
            done.set()

        server, url = await self._serve(handler)
        try:
            async with websockets.connect(url) as client:
                await client.send(_hello(token="secret", device_token="apns-1"))
                await client.send(json.dumps({"type": "talk_start"}))
                # 故意不按 320 字节对齐：一整帧 + 100 字节尾巴
                await client.send(b"\x07" * (BYTES_PER_FRAME + 100))
                await client.send(json.dumps({"type": "talk_end"}))

                downstream = [await asyncio.wait_for(client.recv(), 5) for _ in range(4)]
                await client.send(json.dumps({"type": "hotkey", "key": "1"}))
                await client.send(json.dumps({"type": "bye"}))
                await asyncio.wait_for(done.wait(), 5)
        finally:
            server.close()
            await server.wait_closed()

        assert [json.loads(f) for f in downstream if isinstance(f, str)] == [
            {"type": "asr_final", "text": "看下磁盘"},
            {"type": "say_start", "text": "这就去办"},
            {"type": "say_end"},
        ]
        assert [f for f in downstream if isinstance(f, bytes)] == [
            b"\x55" * BYTES_PER_FRAME
        ]

        # 上行：整帧 + 松手补齐的尾帧，talk_end 排在音频之后
        assert seen[0] == TalkStart()
        assert seen[1] == AudioIn(b"\x07" * BYTES_PER_FRAME)
        assert isinstance(seen[2], AudioIn) and seen[2].pcm[:100] == b"\x07" * 100
        assert seen[3] == TalkEnd()
        # bye 让事件流收尾，所以 hotkey 之后不该再有别的事件
        assert seen[4] == DtmfIn("1")
        assert len(seen) == 5

    async def test_handshake_failure_frame_says_it_is_a_handshake(self, monkeypatch):
        """握手没走完的 error 带 code=handshake：App 认它不挂红横幅（2026-10-31）。"""
        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")

        server, url = await self._serve(_handle)
        try:
            async with websockets.connect(url) as client:
                await client.send(json.dumps({"type": "ping"}))
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["type"] == "error"
                assert frame["code"] == ws_server.ERROR_CODE_HANDSHAKE
        finally:
            server.close()
            await server.wait_closed()

    def test_handshake_timeout_leaves_room_for_a_slow_relay(self):
        # 经 iroh 境外中继实测 5.8 秒才握上手（2026-10-31）。
        assert ws_server.HANDSHAKE_TIMEOUT >= 15

    async def test_bad_token_gets_an_error_frame_then_the_door(self, monkeypatch):
        """鉴权失败即断 —— 对应 SIP 链路的主叫白名单。"""
        ran = False

        async def never(_conn):
            nonlocal ran
            ran = True

        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")
        monkeypatch.setattr(ws_server, "run_session", never)

        server, url = await self._serve(_handle)
        try:
            async with websockets.connect(url) as client:
                await client.send(_hello(token="wrong"))
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["type"] == "error"
                # 客户端靠这两样之一判「鉴权失败，别重试」
                assert frame["code"] == "unauthorized"
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
                assert client.close_code == 4003
        finally:
            server.close()
            await server.wait_closed()

        assert not ran, "握手没过却开了会话"

    async def test_a_loopback_peer_still_needs_the_token(self, monkeypatch):
        """远程服务（iroh 桥，2026-10-30）从 127.0.0.1 连网关：手机经它进来时，网关看到的
        对端就是本机回环。token 校验**只看 .env、不看对端地址**——哪天有人给回环地址加个
        「本机免 token」的豁免，从任何网络进来的人就都免了。这条钉住它。"""
        ran = False

        async def never(_conn):
            nonlocal ran
            ran = True

        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")
        monkeypatch.setattr(ws_server, "run_session", never)

        server, url = await self._serve(_handle)
        assert url.startswith("ws://127.0.0.1:")
        try:
            async with websockets.connect(url) as client:
                await client.send(_hello())  # 不带 token，像一个经桥摸进来的陌生人
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["code"] == "unauthorized"
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
                assert client.close_code == 4003
        finally:
            server.close()
            await server.wait_closed()

        assert not ran, "回环地址没带 token 却开了会话"

    async def test_a_malformed_handshake_is_closed_as_retryable(self, monkeypatch):
        """不是 token 的问题（首帧不对）：4001、code 是 handshake 不是 unauthorized——客户端照常重试。"""
        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")
        server, url = await self._serve(_handle)
        try:
            async with websockets.connect(url) as client:
                await client.send(json.dumps({"type": "talk_start"}))
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["type"] == "error"
                assert frame.get("code") == ws_server.ERROR_CODE_HANDSHAKE
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
                assert client.close_code == 4001
        finally:
            server.close()
            await server.wait_closed()

    async def test_a_dying_session_says_why_before_closing(self, monkeypatch):
        """会话炸了要说一声。最常见的是火山凭据不对，光断线查不出来。"""

        async def boom(_conn):
            raise RuntimeError("连接 ASR 失败：401")

        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "")
        monkeypatch.setattr(ws_server, "run_session", boom)

        server, url = await self._serve(_handle)
        try:
            async with websockets.connect(url) as client:
                await client.send(_hello())
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["type"] == "error"
                assert "401" in frame["message"]
        finally:
            server.close()
            await server.wait_closed()

    async def test_good_token_opens_a_session(self, monkeypatch):
        opened: list[str | None] = []

        async def fake_session(conn):
            opened.append(conn.device_token)

        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")
        monkeypatch.setattr(ws_server, "run_session", fake_session)

        server, url = await self._serve(_handle)
        try:
            async with websockets.connect(url) as client:
                await client.send(_hello(token="secret", device_token="apns-1"))
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
        finally:
            server.close()
            await server.wait_closed()

        assert opened == ["apns-1"]

    async def test_a_closed_connection_is_logged_with_why_and_how_long(self, monkeypatch):
        """断开要留一行日志（2026-10-19，远程连接不稳）：以前只记「连接建立」，
        iOS 走 DERP 中继时通话每 ~42 秒断一次，看不出是谁关的、为什么。"""

        async def until_closed(conn):
            async for _ in conn.messages():
                pass

        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "")
        monkeypatch.setattr(ws_server, "run_session", until_closed)

        with capture_logs() as logs:
            server, url = await self._serve(_handle)
            try:
                async with websockets.connect(url) as client:
                    await client.send(_hello(platform="ios"))
                    await client.close(code=1000, reason="bye")

                async def logged():
                    while not any(e["event"] == "WS 连接关闭" for e in logs):
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(logged(), 5)
            finally:
                server.close()
                await server.wait_closed()

        [entry] = [e for e in logs if e["event"] == "WS 连接关闭"]
        assert entry["peer"].startswith("127.0.0.1:")
        assert entry["platform"] == "ios"
        assert entry["close_code"] == 1000
        assert entry["close_reason"] == "bye"
        assert entry["rcvd"] == "1000 bye"
        assert entry["对端先关"] is True
        assert isinstance(entry["时长秒"], float) and entry["时长秒"] >= 0


class TestKeepalive:
    """网关的 keepalive 要比库默认的 20/20 宽（2026-10-19，远程连接不稳）。"""

    async def test_serve_forever_passes_an_explicit_lenient_keepalive(self, monkeypatch):
        seen: dict = {}

        class _Stop(Exception):
            pass

        class FakeServe:
            def __init__(self, handler, host, port, **kwargs):
                seen.update(kwargs)

            async def __aenter__(self):
                raise _Stop

            async def __aexit__(self, *exc):
                return False

        class FakeDispatcher:
            async def run_forever(self):
                await asyncio.Future()

        class FakeLedger:
            def flush(self):
                pass

        monkeypatch.setattr(ws_server.settings, "volc_app_id", "app")
        monkeypatch.setattr(ws_server.settings, "volc_access_token", "token")
        monkeypatch.setattr(ws_server, "serve", FakeServe)
        monkeypatch.setattr(ws_server, "event_hub", lambda: object())
        monkeypatch.setattr(ws_server, "app_dispatcher", lambda *_: FakeDispatcher())
        monkeypatch.setattr(ws_server, "process_ledger", lambda: FakeLedger())

        with pytest.raises(_Stop):
            await ws_server.serve_forever("127.0.0.1", 0)

        # max_size（2026-11-01）：发图片那一帧是几 MiB 的 base64，库默认 1 MiB 会直接关连接。
        assert seen == {"ping_interval": 20.0, "ping_timeout": 30.0, "max_size": 6 * 1024 * 1024}
        # 超时要比间隔长：DERP 中继下 pong 晚到几秒是常态，不能一次没赶上就判死。
        assert ws_server.WS_PING_TIMEOUT > ws_server.WS_PING_INTERVAL


class TestCliArgs:
    """命令行只覆盖监听地址，其余仍走 .env。"""

    def test_defaults_come_from_settings(self):
        args = _parse_args([])
        assert (args.host, args.port) == (
            ws_server.settings.ws_host,
            ws_server.settings.ws_port,
        )

    def test_overrides_are_taken(self):
        args = _parse_args(["--host", "127.0.0.1", "--port", "9099"])
        assert (args.host, args.port) == ("127.0.0.1", 9099)


class FakeTasks:
    """够 AppClient / EventHub 用的最小 TaskClient。"""

    def __init__(self, sessions=None, transcript=None) -> None:
        self.sessions = list(sessions or [])
        # agent_session_id -> [事件字典]
        self.transcript = dict(transcript or {})
        self.decided: list[tuple[str, str]] = []
        self.answered: list[tuple[str, object]] = []
        self.created: list[str | None] = []
        self.transcript_calls: list[tuple[str, int]] = []
        # 此刻挂在服务端等人按的权限请求
        self.pending: list[dict] = []
        # 待播报队列（M6：report_accept 冷启动那条路要按 task_id 取回来）
        self.announcements: list[PendingAnnouncement] = []
        self.marked: list[str] = []
        self.closed = False
        # (agent_session_id, diff_id) -> 完整 diff（2026-10-02，全屏查看）
        self.diffs: dict[tuple[str, str], dict] = {}
        self.diff_calls: list[tuple[str, str]] = []

    async def list_agent_sessions(self, *, include_archived=False):
        self.list_include_archived = include_archived
        return list(self.sessions)

    async def get_agent_session(self, agent_session_id):
        for session in self.sessions:
            if session.id == agent_session_id:
                return session
        raise TaskServerError(f"没有会话 {agent_session_id}")

    async def create_agent_session(self, workdir=None, title=""):
        self.created.append(workdir)
        session = AgentSession(
            id=f"s{len(self.sessions) + 1}", title=title, workdir=workdir or "/proj",
            status="idle",
        )
        self.sessions.insert(0, session)
        return session

    async def agent_session_transcript(self, agent_session_id, after=0):
        self.transcript_calls.append((agent_session_id, after))
        return [
            e for e in self.transcript.get(agent_session_id, []) if e["seq"] > after
        ]

    async def pending_permissions(self):
        return list(self.pending)

    async def get_task(self, task_id):
        for item in self.announcements:
            if item.task_id == task_id:
                return item
        raise TaskServerError(f"没有任务 {task_id}")

    async def mark_announced(self, task_id, *, status=None):
        self.marked.append(task_id)

    async def decide_permission(self, request_id, decision):
        self.decided.append((request_id, decision))

    async def answer_permission(self, request_id, choice):
        self.answered.append((request_id, choice))

    async def agent_session_diff(self, agent_session_id, diff_id):
        self.diff_calls.append((agent_session_id, diff_id))
        found = self.diffs.get((agent_session_id, diff_id))
        if found is None:
            raise TaskServerError("GET 返回 404：没有这份 diff", status_code=404)
        return dict(found)

    async def aclose(self):
        self.closed = True


def _session(id_: str, title: str = "甲", status: str = "idle") -> AgentSession:
    return AgentSession(id=id_, title=title, workdir="/proj", status=status)


def _event(seq: int, kind: str = "assistant_text", text: str = "改完了") -> dict:
    return {"seq": seq, "kind": kind, "ts": "2026-09-07T00:00:00+00:00",
            "task_id": "t1", "payload": {"text": text}}


def _client(fake: FakeServerConn, tasks: FakeTasks) -> AppClient:
    return AppClient(WsConnection(fake), tasks)


class TestAppClientSessions:
    """握手之后的会话面：列表、绑定、补齐。"""

    async def test_session_list_goes_out_after_the_handshake(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1"), _session("s2", "乙")])
        await _client(fake, tasks).send_session_list()
        [frame] = fake.text_frames
        assert frame["type"] == "session_list"
        assert [s["id"] for s in frame["sessions"]] == ["s1", "s2"]
        assert frame["sessions"][1]["title"] == "乙"

    async def test_a_dead_task_server_says_so_instead_of_hanging(self):
        class Broken(FakeTasks):
            async def list_agent_sessions(self, **_):
                raise TaskServerError("连不上")

        fake = FakeServerConn()
        await _client(fake, Broken()).send_session_list()
        assert fake.text_frames[0]["type"] == "error"

    async def test_session_open_binds_and_replays_the_transcript(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")], {"s1": [_event(1), _event(2)]})
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "s1"})

        assert client.agent_session_id == "s1"
        kinds = [f["type"] for f in fake.text_frames]
        assert kinds == ["session_event", "transcript", "transcript"]
        assert [f["seq"] for f in fake.text_frames[1:]] == [1, 2]

    async def test_reconnecting_with_after_seq_only_sends_the_tail(self):
        """断线重连补齐：一个会话的 transcript 可能上千行，不能整段重传。"""
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")], {"s1": [_event(1), _event(2), _event(3)]})
        client = _client(fake, tasks)
        await client.handle_control(
            {"type": "session_open", "session_id": "s1", "after_seq": 2}
        )
        assert tasks.transcript_calls == [("s1", 2)]
        assert [f["seq"] for f in fake.text_frames if f["type"] == "transcript"] == [3]

    async def test_session_open_new_creates_one(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        client = _client(fake, tasks)
        await client.handle_control(
            {"type": "session_open", "session_id": "new", "workdir": "/proj/x"}
        )
        assert tasks.created == ["/proj/x"]
        assert client.agent_session_id == "s1"

    async def test_session_open_latest_takes_the_first(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s9"), _session("s8")])
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "latest"})
        assert client.agent_session_id == "s9"

    async def test_latest_with_no_sessions_creates_one(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "latest"})
        assert client.agent_session_id == "s1"

    async def test_an_unknown_session_is_an_error_not_a_disconnect(self):
        """一次操作没成功不该让用户以为整条链路断了。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks())
        await client.handle_control({"type": "session_open", "session_id": "nope"})
        assert fake.text_frames[0]["type"] == "error"
        assert not fake.closed

    async def test_session_close_stops_the_transcript(self):
        """退出会话页之后服务端不该再推那个会话的 transcript（M5）。

        之前是照推不误、App 收到再丢掉 —— 一个跑得正欢的会话每秒十几条，
        全是白花的带宽。
        """
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")]))
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        fake.sent.clear()

        await client.handle_control({"type": "session_close"})
        assert client.agent_session_id is None

        await client.deliver(
            ServerEvent(
                seq=1, type="transcript",
                data={"session_id": "s1", "seq": 7, "kind": "assistant_text",
                      "payload": {"text": "还在跑"}},
            )
        )
        assert fake.text_frames == []

    async def test_session_close_keeps_the_list_page_alive(self):
        """解绑的是会话，不是连接：列表页还得继续收状态变化。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")]))
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        await client.handle_control({"type": "session_close"})
        fake.sent.clear()

        await client.deliver(
            ServerEvent(seq=2, type="session", data={"id": "s1", "status": "running"})
        )
        assert fake.text_frames[0]["type"] == "session_event"
        assert not fake.closed

    async def test_closing_resets_the_catch_up_cursor(self):
        """留着上一个会话的 seq，下一个会话前面的行会被当成"发过了"吞掉。"""
        fake = FakeServerConn()
        tasks = FakeTasks(
            [_session("s1"), _session("s2")],
            {"s1": [_event(1), _event(2), _event(3)], "s2": [_event(1)]},
        )
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        assert client.last_seq == 3
        await client.handle_control({"type": "session_close"})
        assert client.last_seq == 0

        fake.sent.clear()
        await client.handle_control({"type": "session_open", "session_id": "s2"})
        assert [f["seq"] for f in fake.text_frames if f["type"] == "transcript"] == [1]

    async def test_the_red_dot_counters_ride_along(self):
        """列表页红点的原料（M5）。网关不解释，原样转发。"""
        fake = FakeServerConn()
        session = AgentSession(
            id="s1", title="甲", workdir="/proj", status="waiting",
            pending_permissions=2, unread_reports=3,
        )
        await _client(fake, FakeTasks([session])).send_session_list()
        row = fake.text_frames[0]["sessions"][0]
        assert (row["pending_permissions"], row["unread_reports"]) == (2, 3)

    async def test_binding_tells_the_outside_world(self):
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")]))
        bound: list[str] = []
        client.on_bind = bound.append
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        # 不接这根线的话，App session_open 到了 s1，说出口的话却派到别处
        assert bound == ["s1"]


class TestPendingPermissionsOnConnect:
    """后连上来的 App 也得看到"正在等你按"的那条。

    权限请求只在发生的那一刻推一次。App 是后连上来的（或者刚重连），那一刻
    它不在，屏幕上就一个按钮都没有——而模型正阻塞在那次调用上等人。
    """

    async def test_pending_requests_are_replayed(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        tasks.pending = [
            {"request_id": "r1", "session_id": "s1", "tool": "Bash", "kind": "confirm"}
        ]
        await _client(fake, tasks).send_pending_permissions()
        assert fake.text_frames[0]["type"] == "permission_request"
        assert fake.text_frames[0]["request_id"] == "r1"

    async def test_nothing_pending_sends_nothing(self):
        fake = FakeServerConn()
        await _client(fake, FakeTasks()).send_pending_permissions()
        assert fake.text_frames == []

    async def test_a_dead_task_server_does_not_break_the_connection(self):
        class Broken(FakeTasks):
            async def pending_permissions(self):
                raise TaskServerError("连不上")

        fake = FakeServerConn()
        await _client(fake, Broken()).send_pending_permissions()  # 不该抛
        assert not fake.closed


class TestAppClientFanout:
    """谁该收哪条事件。"""

    async def test_only_the_current_sessions_transcript_arrives(self):
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")]))
        await client.bind(_session("s1"))
        fake.sent.clear()

        await client.deliver(
            ServerEvent(seq=1, type="transcript", data={"session_id": "s2", "seq": 1})
        )
        assert fake.text_frames == []  # 别的会话的，不该串台

        await client.deliver(
            ServerEvent(
                seq=2, type="transcript",
                data={"session_id": "s1", "seq": 1, "kind": "assistant_text",
                      "payload": {"text": "好了"}},
            )
        )
        assert fake.text_frames[0]["type"] == "transcript"
        assert fake.text_frames[0]["event"]["payload"] == {"text": "好了"}

    async def test_session_events_are_pushed_even_for_other_sessions(self):
        """列表页要看所有会话的状态，漏推等于用户看不到别的会话在跑。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks())
        await client.deliver(
            ServerEvent(seq=1, type="session", data={"id": "s7", "status": "running"})
        )
        assert fake.text_frames[0] == {
            "type": "session_event",
            "session": {"id": "s7", "status": "running"},
        }

    async def test_permission_requests_are_pushed_for_every_session(self):
        """红点要在列表页上亮起来，而看列表的人未必开着那个会话。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks())
        await client.bind(_session("s1"))
        fake.sent.clear()
        await client.deliver(
            ServerEvent(
                seq=1, type="permission_request",
                data={"request_id": "r1", "session_id": "s2", "tool": "Bash"},
            )
        )
        assert fake.text_frames[0]["type"] == "permission_request"
        assert fake.text_frames[0]["session_id"] == "s2"

    async def test_task_events_go_out(self):
        fake = FakeServerConn()
        client = _client(fake, FakeTasks())
        await client.deliver(ServerEvent(seq=1, type="task", data={"id": "t1"}))
        assert fake.text_frames[0] == {"type": "task_event", "task": {"id": "t1"}}

    async def test_duplicate_seqs_are_dropped(self):
        """补齐和实时流会重叠，同一条不能推两次。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")], {"s1": [_event(1)]}))
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        fake.sent.clear()
        await client.deliver(
            ServerEvent(seq=9, type="transcript", data={"session_id": "s1", "seq": 1})
        )
        assert fake.text_frames == []

    async def test_reset_makes_the_client_pull_everything_again(self):
        """补不齐就重拉全量。装作没事的后果是会话页停在一个不存在的状态上。"""
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")], {"s1": [_event(1)]})
        client = _client(fake, tasks)
        await client.bind(_session("s1"))
        fake.sent.clear()
        # 断流期间又发生了一条
        tasks.transcript["s1"].append(_event(2))
        await client.deliver(ServerEvent(seq=5, type="reset", data={"reason": "x"}))
        kinds = [f["type"] for f in fake.text_frames]
        assert kinds == ["session_list", "transcript"]  # 没有挂着的权限请求
        assert fake.text_frames[1]["seq"] == 2


class TestAppClientButtons:
    async def test_permission_frame_reaches_the_request(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        client = _client(fake, tasks)
        await client.handle_control(
            {"type": "permission", "request_id": "r1", "decision": "allow"}
        )
        assert tasks.decided == [("r1", "allow")]

    async def test_allow_always_passes_through(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        await _client(fake, tasks).handle_control(
            {"type": "permission", "request_id": "r1", "decision": "allow_always"}
        )
        assert tasks.decided == [("r1", "allow_always")]

    async def test_a_bogus_decision_is_refused_locally(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        await _client(fake, tasks).handle_control(
            {"type": "permission", "request_id": "r1", "decision": "maybe"}
        )
        assert tasks.decided == []
        assert fake.text_frames[0]["type"] == "error"

    async def test_answer_frame_reaches_the_question(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        await _client(fake, tasks).handle_control(
            {"type": "answer", "request_id": "r2", "choice": 2}
        )
        assert tasks.answered == [("r2", 2)]

    async def test_answer_without_a_choice_is_refused(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        await _client(fake, tasks).handle_control({"type": "answer", "request_id": "r2"})
        assert tasks.answered == []
        assert fake.text_frames[0]["type"] == "error"

    async def test_a_failing_server_does_not_kill_the_connection(self):
        class Broken(FakeTasks):
            async def decide_permission(self, request_id, decision):
                raise TaskServerError("409 已经不在等了")

        fake = FakeServerConn()
        await _client(fake, Broken()).handle_control(
            {"type": "permission", "request_id": "r1", "decision": "allow"}
        )
        assert fake.text_frames[0]["type"] == "error"
        assert not fake.closed


class TestControlFramesOnTheTransport:
    async def test_control_frames_go_to_the_handler_not_the_session(self):
        seen: list[dict] = []

        async def on_control(msg):
            seen.append(msg)

        fake = FakeServerConn(
            [
                json.dumps({"type": "session_open", "session_id": "s1"}),
                json.dumps({"type": "permission", "request_id": "r1", "decision": "allow"}),
                json.dumps({"type": "talk_start"}),
            ]
        )
        transport = WsTransport(WsConnection(fake), on_control=on_control)
        events = [event async for event in transport.events()]
        # 控制帧不是"通话里发生的事"，不该变成 TransportEvent
        assert events == [TalkStart()]
        assert [m["type"] for m in seen] == ["session_open", "permission"]

    async def test_status_reaches_the_control_handler(self):
        """Mac 控制台每 3 秒一帧 status。它以前没登记在 CONTROL_TYPES 里，
        一路掉进「未知的 WS 文本帧」，控制台从没收到过回帧（2026-09-28）。"""
        seen: list[dict] = []

        async def on_control(msg):
            seen.append(msg)

        fake = FakeServerConn([json.dumps({"type": "status"})])
        transport = WsTransport(WsConnection(fake), on_control=on_control)
        with capture_logs() as logs:
            events = [event async for event in transport.events()]
        assert events == []
        assert [m["type"] for m in seen] == ["status"]
        assert not [e for e in logs if e["event"] == "未知的 WS 文本帧"]

    async def test_without_a_handler_they_are_dropped_not_crashed(self):
        fake = FakeServerConn([json.dumps({"type": "permission", "request_id": "r"})])
        assert await _drain(fake) == []


class TestEventHub:
    """一条 SSE 订阅扇给所有连接。"""

    def _hub_with(self, *clients) -> EventHub:
        hub = EventHub(FakeTasks())
        for client in clients:
            hub.add(client)
        return hub

    async def test_each_connection_only_sees_its_own_transcript(self):
        """两个 App 各开一个会话，各看各的 —— 但都收到对方的 session_event。"""
        fake_a, fake_c = FakeServerConn(), FakeServerConn()
        a, c = _client(fake_a, FakeTasks()), _client(fake_c, FakeTasks())
        await a.bind(_session("A"))
        await c.bind(_session("C"))
        fake_a.sent.clear()
        fake_c.sent.clear()

        hub = self._hub_with(a, c)
        await hub._fanout(
            ServerEvent(seq=1, type="transcript", data={"session_id": "A", "seq": 1})
        )
        await hub._fanout(
            ServerEvent(seq=2, type="session", data={"id": "C", "status": "running"})
        )

        assert [f["type"] for f in fake_a.text_frames] == ["transcript", "session_event"]
        assert [f["type"] for f in fake_c.text_frames] == ["session_event"]

    async def test_a_broken_connection_does_not_starve_the_others(self):
        class Exploding(FakeServerConn):
            async def send(self, data):
                raise RuntimeError("这条连接坏了")

        fake_ok = FakeServerConn()
        ok = _client(fake_ok, FakeTasks())
        await ok.bind(_session("A"))
        fake_ok.sent.clear()
        # 这条连接每次发送都抛，扇出不该被它带倒
        bad = _client(Exploding(), FakeTasks())
        hub = self._hub_with(bad, ok)
        await hub._fanout(
            ServerEvent(seq=1, type="transcript", data={"session_id": "A", "seq": 1})
        )
        assert [f["type"] for f in fake_ok.text_frames] == ["transcript"]

    async def test_a_restarted_task_server_triggers_a_full_resync(self):
        """服务端的全局 seq 是进程内计数，号往回走只可能是它重启过。"""
        fake = FakeServerConn()
        client = _client(fake, FakeTasks([_session("s1")], {"s1": [_event(1)]}))
        await client.bind(_session("s1"))
        fake.sent.clear()
        hub = self._hub_with(client)
        await hub._fanout(ServerEvent(seq=50, type="task", data={}))
        fake.sent.clear()
        await hub._fanout(ServerEvent(seq=1, type="session", data={"id": "s1"}))
        assert fake.text_frames[0]["type"] == "session_list"


class TestStatusFrame:
    """Mac 控制台那条 ``status`` 帧：谁连着、连了多久（2026-09-16）。

    这个问题只有服务端答得出来——``EventHub._clients`` 是纯进程内部状态，
    在这条帧之前没有任何一条路把它拿出来；App 自己那条 WS 的状态只回答得了
    「我连上了没」。
    """

    def _conn(self, port: int = 55123) -> FakeServerConn:
        fake = FakeServerConn()
        fake.remote_address = ("10.0.0.9", port)
        return fake

    def _client_on(self, hub: EventHub, fake: FakeServerConn) -> AppClient:
        return AppClient(WsConnection(fake), FakeTasks(), hub=hub)

    async def test_the_control_frame_answers_with_a_status_frame(self):
        hub = EventHub(FakeTasks())
        fake = self._conn()
        client = self._client_on(hub, fake)
        hub.add(client)
        await client.handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert frame["type"] == "status"
        assert frame["count"] == 1
        assert frame["clients"][0]["peer"] == "10.0.0.9:55123"

    async def test_two_connections_from_one_device_are_both_listed(self):
        """一台设备两条并发连接是真实发生过的事（同一部 iPhone 两个 CallSession）。

        按设备去重会把「两条连着」显示成「一条」，而那正是控制台要如实
        回答的问题。
        """
        hub = EventHub(FakeTasks())
        first, second = self._conn(55123), self._conn(55124)
        hub.add(self._client_on(hub, first))
        hub.add(self._client_on(hub, second))
        snapshot = hub.snapshot()
        assert snapshot["count"] == 2
        assert sorted(row["peer"] for row in snapshot["clients"]) == [
            "10.0.0.9:55123",
            "10.0.0.9:55124",
        ]

    async def test_rows_are_ordered_so_the_console_does_not_jitter(self):
        """set 的迭代顺序不稳，控制台每 3 秒刷一次就会自己跳来跳去。"""
        hub = EventHub(FakeTasks())
        for port, age in ((55101, 10.0), (55102, 300.0), (55103, 60.0)):
            client = self._client_on(hub, self._conn(port))
            client.connected_at = 1000.0 - age
            hub.add(client)
        snapshot = hub.snapshot(now=1000.0)
        assert [row["connected_seconds"] for row in snapshot["clients"]] == [300, 60, 10]

    async def test_without_a_hub_it_still_reports_itself(self):
        """回一个空列表的话，控制台会显示「没有客户端连着」——而问这句话的
        人自己就连着。"""
        fake = self._conn()
        await _client(fake, FakeTasks()).handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert frame["type"] == "status"
        assert frame["count"] == 1
        assert frame["clients"][0]["peer"] == "10.0.0.9:55123"

    async def test_an_empty_gateway_says_zero_not_an_error(self):
        assert EventHub(FakeTasks()).snapshot() == {"count": 0, "clients": []}

    async def test_connected_seconds_counts_up_and_never_goes_negative(self):
        client = _client(self._conn(), FakeTasks())
        assert client.snapshot(client.connected_at + 42.9)["connected_seconds"] == 42
        # 时钟往回走（不该发生，但那个 max(0, …) 就是为它留的）
        assert client.snapshot(client.connected_at - 5)["connected_seconds"] == 0

    async def test_the_bound_session_comes_along(self):
        client = _client(self._conn(), FakeTasks())
        assert client.snapshot()["agent_session_id"] is None
        await client.bind(_session("s1"))
        assert client.snapshot()["agent_session_id"] == "s1"

    async def test_the_platform_from_hello_comes_along(self):
        """控制台靠它把手机和 Mac app 自己分开。"""
        fake = FakeServerConn([_hello(platform="ios")])
        fake.remote_address = ("100.64.0.7", 50000)
        conn = WsConnection(fake)
        await conn.handshake("")
        hub = EventHub(FakeTasks())
        hub.add(AppClient(conn, FakeTasks(), hub=hub))
        [row] = hub.snapshot()["clients"]
        assert row["platform"] == "ios"

    async def test_an_old_client_reports_a_null_platform(self):
        client = _client(self._conn(), FakeTasks())
        assert "platform" in client.snapshot()
        assert client.snapshot()["platform"] is None

    async def test_the_peer_is_remembered_not_read_back_off_a_dead_socket(self):
        """连接一关 remote_address 就可能没了，而 status 问的正是这个值。"""
        fake = self._conn()
        client = _client(fake, FakeTasks())
        fake.remote_address = None
        assert client.snapshot()["peer"] == "10.0.0.9:55123"


class TestStatusFrameHealth:
    """``status`` 帧多带的两样：网关跑了多久、识别服务是好是坏（Mac 控制台首页，
    2026-09-24）。老客户端只读 count / clients，多出来的键不碍事。"""

    def _conn(self) -> FakeServerConn:
        fake = FakeServerConn()
        fake.remote_address = ("10.0.0.9", 55123)
        return fake

    async def test_uptime_counts_from_process_start(self, monkeypatch):
        monkeypatch.setattr(ws_server, "PROCESS_STARTED_AT", 1000.0)
        assert ws_server.gateway_health(now=1000.0 + 3 * 3600 + 0.7)["uptime_seconds"] == 10800
        # 时钟不会往回走，但万一：不报负数
        assert ws_server.gateway_health(now=990.0)["uptime_seconds"] == 0

    async def test_the_frame_carries_uptime_and_asr(self, monkeypatch):
        monkeypatch.setattr(ws_server, "ASR_HEALTH", AsrHealth())
        hub = EventHub(FakeTasks())
        fake = self._conn()
        hub.add(AppClient(WsConnection(fake), FakeTasks(), hub=hub))
        await hub.clients.copy().pop().handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert frame["count"] == 1
        assert isinstance(frame["uptime_seconds"], int)
        assert frame["asr"] == {
            "state": "unknown",
            "provider": "豆包 2.0",
            "error": None,
            "error_at": None,
        }

    async def test_the_hubless_path_carries_them_too(self, monkeypatch):
        monkeypatch.setattr(ws_server, "ASR_HEALTH", AsrHealth())
        fake = self._conn()
        await _client(fake, FakeTasks()).handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert "uptime_seconds" in frame
        assert frame["asr"]["state"] == "unknown"

    async def test_a_permanent_asr_error_shows_up_in_the_frame(self, monkeypatch):
        health = AsrHealth()
        health.note_fatal(AsrFatalError(45000292, "quota exceeded"), now=1_700_000_000.0)
        monkeypatch.setattr(ws_server, "ASR_HEALTH", health)
        fake = self._conn()
        await _client(fake, FakeTasks()).handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert frame["asr"]["state"] == "error"
        assert "额度" in frame["asr"]["error"]
        # 送出去的是人话，英文原文不出门
        assert "quota" not in frame["asr"]["error"]
        assert frame["asr"]["error_at"] == 1_700_000_000


class TestGreetingWaitsForTheSessionPage:
    """「你好，我在」必须在用户**进了会话**之后才响。

    M4 验收时撞到的：CallSession 一起来就念，那一刻 App 还停在会话列表页，
    音频引擎的播放这半边刚起、也没人在听 —— 二进制帧到了直接掉地上，用户
    从头到尾没听见一声问候。语义上这句话属于「进了会话」，所以挪到第一次
    session_open 绑定成功之后。
    """

    @staticmethod
    def _wire(monkeypatch, tasks: FakeTasks, script: list[dict]):
        """把 run_session 的外围全换成假件，只留问候语这条线。

        返回 (说过的话, 假会话)。假会话的 run() 就是把 script 里的控制帧
        依次喂给 AppClient —— 真实链路上它们从 WsTransport 的读循环进来。
        """
        spoken: list[str] = []

        class FakeSession:
            def __init__(self, on_control):
                self.on_control = on_control

            async def agent_state_changed(self) -> None:
                pass

            async def say(self, text: str) -> None:
                spoken.append(text)

            async def report(self, text: str, after=None, **_kw) -> None:
                spoken.append(text)
                if after is not None:
                    await after()

            async def expect_report(self, task_id: str) -> None:
                pass

            def retract_progress(self, task_id, status) -> None:
                pass

            async def run(self) -> None:
                for msg in script:
                    await self.on_control(msg)
                    await asyncio.sleep(0)
                await asyncio.sleep(0)

        made: list[FakeSession] = []

        def fake_make_session(conn, asr, tts, router, context, on_control=None, **_kw):
            session = FakeSession(on_control)
            made.append(session)
            return session

        class FakeCM:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class FakeRouter:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            async def arm(self):
                pass

            async def handle_dtmf(self, digit):
                return None

        class FakeHub:
            def __init__(self):
                self.clients = set()

            def add(self, client):
                self.clients.add(client)

            def discard(self, client):
                self.clients.discard(client)

        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: tasks)
        monkeypatch.setattr(ws_server, "event_hub", FakeHub)
        monkeypatch.setattr(ws_server, "AsrSession", FakeCM)
        monkeypatch.setattr(ws_server, "TtsClient", FakeCM)
        monkeypatch.setattr(ws_server, "DialogRouter", FakeRouter)
        monkeypatch.setattr(ws_server, "_make_session", fake_make_session)
        monkeypatch.setattr(ws_server, "asr_credentials", lambda s: None)
        monkeypatch.setattr(ws_server, "tts_credentials", lambda s: None)
        return spoken, made

    async def test_nothing_is_said_before_a_session_is_opened(self, monkeypatch):
        tasks = FakeTasks([_session("s1")])
        spoken, _ = self._wire(monkeypatch, tasks, script=[])
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert spoken == [], "用户还在列表页就把问候语念了"

    async def test_greeting_follows_the_first_bind(self, monkeypatch):
        tasks = FakeTasks([_session("s1")])
        spoken, _ = self._wire(
            monkeypatch, tasks, script=[{"type": "session_open", "session_id": "s1"}]
        )
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert spoken == [ws_server.DEFAULT_GREETING]

    async def test_switching_sessions_does_not_greet_again(self, monkeypatch):
        """列表页点进另一个会话也走 bind，每次问一遍就成了复读机。"""
        tasks = FakeTasks([_session("s1"), _session("s2", "乙")])
        spoken, _ = self._wire(
            monkeypatch,
            tasks,
            script=[
                {"type": "session_open", "session_id": "s1"},
                {"type": "session_open", "session_id": "s2"},
            ],
        )
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert spoken == [ws_server.DEFAULT_GREETING]

    async def test_closing_the_session_page_then_reopening_greets_again(self, monkeypatch):
        """M6 验收报的坑：进会话页 → 退出 → 再新建会话，第二次绑定没了问候语。

        「已经问候过」说的是"这一次进的会话"，不是"这条 WS 连接活过没有"。
        session_close 要把这个状态清掉，下次 session_open 才会重新问候。
        """
        tasks = FakeTasks([_session("s1")])
        spoken, _ = self._wire(
            monkeypatch,
            tasks,
            script=[
                {"type": "session_open", "session_id": "s1"},
                {"type": "session_close"},
                {"type": "session_open", "session_id": "s1"},
            ],
        )
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert spoken == [ws_server.DEFAULT_GREETING, ws_server.DEFAULT_GREETING], (
            "退出会话页再进去，应该像第一次进来一样重新听到问候"
        )

    async def test_closing_mid_greeting_cancels_it_and_a_reopen_still_greets(
        self, monkeypatch
    ):
        """问候还没念完用户就退出了会话页——没念完的那半句没有意义，直接
        掐掉；重新进来还是该听到一句完整的「你好，我在」，而不是因为
        "已经问候过"被吞掉，也不该和新的问候叠在一起变成两句话。

        需要比 ``_wire`` 默认脚本更细的时序（"等第一句问候真的开始念了才去
        关会话页"），所以这里不走 ``_wire``，自己接一套能卡住 say() 的假件。
        """
        tasks = FakeTasks([_session("s1")])
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()
        spoken: list[str] = []

        class SlowSession:
            def __init__(self, on_control):
                self.on_control = on_control

            async def agent_state_changed(self) -> None:
                pass

            async def say(self, text: str) -> None:
                # 只有第一句（那句会被取消的）等门；重开之后的第二句直接过，
                # 不然测试自己会卡死。
                if not started.is_set():
                    started.set()
                    try:
                        await release.wait()
                    except asyncio.CancelledError:
                        cancelled.set()
                        raise
                spoken.append(text)

            async def report(self, text: str, after=None, **_kw) -> None:
                spoken.append(text)
                if after is not None:
                    await after()

            async def expect_report(self, task_id: str) -> None:
                pass

            def retract_progress(self, task_id, status) -> None:
                pass

            async def run(self) -> None:
                await self.on_control({"type": "session_open", "session_id": "s1"})
                await started.wait()  # 第一句问候确实已经开口了，再关会话页
                await self.on_control({"type": "session_close"})
                await asyncio.sleep(0)  # 让取消真正落地
                await self.on_control({"type": "session_open", "session_id": "s1"})
                await asyncio.sleep(0)
                await asyncio.sleep(0)

        def fake_make_session(conn, asr, tts, router, context, on_control=None, **_kw):
            return SlowSession(on_control)

        class FakeCM:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class FakeRouter:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            async def arm(self):
                pass

            async def handle_dtmf(self, digit):
                return None

        class FakeHub:
            def __init__(self):
                self.clients = set()

            def add(self, client):
                self.clients.add(client)

            def discard(self, client):
                self.clients.discard(client)

        monkeypatch.setattr(ws_server, "TaskClient", lambda *a, **kw: tasks)
        monkeypatch.setattr(ws_server, "event_hub", FakeHub)
        monkeypatch.setattr(ws_server, "AsrSession", FakeCM)
        monkeypatch.setattr(ws_server, "TtsClient", FakeCM)
        monkeypatch.setattr(ws_server, "DialogRouter", FakeRouter)
        monkeypatch.setattr(ws_server, "_make_session", fake_make_session)
        monkeypatch.setattr(ws_server, "asr_credentials", lambda s: None)
        monkeypatch.setattr(ws_server, "tts_credentials", lambda s: None)

        await ws_server.run_session(WsConnection(FakeServerConn()))

        assert cancelled.is_set(), "旧的问候任务应该被取消，而不是继续念到底"
        assert spoken == [ws_server.DEFAULT_GREETING], (
            "被取消的那句不算数，只有重开之后这句真的念完了"
        )

    async def test_a_report_accept_bind_does_not_speak_the_greeting(self, monkeypatch):
        """接一条播报顺带绑定的会话——不该被问候语抢了音频通道。

        问候语和播报稿念的是同一条音频通道，叠在一起谁都听不清；用户接的
        是一条播报，第一句该听到的是播报内容而不是「你好，我在」。
        """
        tasks = FakeTasks([_session("s1")])
        tasks.announcements = [_announcement("t-1", text="装好了。", session="s1")]
        spoken, _ = self._wire(
            monkeypatch,
            tasks,
            script=[{"type": "report_accept", "task_id": "t-1"}],
        )
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert ws_server.DEFAULT_GREETING not in spoken
        assert spoken == ["装好了。 汇报完毕。"]

    async def test_a_failed_bind_does_not_burn_the_greeting(self, monkeypatch):
        """绑不上（会话号不存在）只回一帧 error，问候语该留给下一次。"""
        tasks = FakeTasks([_session("s1")])
        spoken, _ = self._wire(
            monkeypatch,
            tasks,
            script=[
                {"type": "session_open", "session_id": "不存在"},
                {"type": "session_open", "session_id": "s1"},
            ],
        )
        await ws_server.run_session(WsConnection(FakeServerConn()))
        assert spoken == [ws_server.DEFAULT_GREETING]

    async def test_the_app_path_opens_no_idle_asr_request(self, monkeypatch):
        """App 这条路上，ASR 会话不许跟着连接活一辈子。

        这两个 False 就是 2026-09-17 那次配额事故的止血点，各堵一个静音来源：
        `connect_on_enter` 堵的是「连上就开会话、然后靠保活静音吊着」，
        `pad_uplink` 堵的是 `_catch_up` 按墙钟补静音（那是给会丢帧的 SIP
        链路准备的，App 自己按 20ms 定时送帧，不缺那一段）。
        """
        tasks = FakeTasks([_session("s1")])
        captured: dict = {}

        class CapturingAsr:
            def __init__(self, *a, **kw):
                captured.update(kw)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        self._wire(monkeypatch, tasks, script=[])
        monkeypatch.setattr(ws_server, "AsrSession", CapturingAsr)
        await ws_server.run_session(WsConnection(FakeServerConn()))

        assert captured["connect_on_enter"] is False
        assert captured["pad_uplink"] is False

    async def test_a_dead_asr_tells_the_user_in_chinese(self, monkeypatch):
        """ASR 撞上永久性错误时，用户必须在 App 上看得见。

        2026-09-17 那天用户看到的是「按住说话一切正常，就是永远不出字」——
        真相全在网关日志里（37 万行），屏幕上一个字都没有。现在它走 `error`
        文本帧，落到会话页顶上那条红横幅。
        """
        tasks = FakeTasks([_session("s1")])
        captured: dict = {}

        class CapturingAsr:
            def __init__(self, *a, **kw):
                captured.update(kw)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        self._wire(monkeypatch, tasks, script=[])
        monkeypatch.setattr(ws_server, "AsrSession", CapturingAsr)
        fake = FakeServerConn()
        await ws_server.run_session(WsConnection(fake))

        detail = '{"error":"quota exceeded for types: audio_duration_lifetime"}'
        await captured["on_fatal"](AsrFatalError(45000292, detail))

        errors = [f for f in fake.text_frames if f["type"] == "error"]
        assert errors, "永久性错误没有送到 App"
        assert "额度" in errors[0]["message"]
        # 英文原文不许出现：仓库里已经有一笔「英文 API 错误被 TTS 原样念出来」
        # 的技术债，这条新错误不许掉进同一个坑。
        assert "quota" not in errors[0]["message"].lower()

    async def test_the_call_session_itself_no_longer_greets(self):
        """构造 CallSession 时 greeting 必须是空的，否则又会在起来那一刻念。"""
        made: dict = {}

        class Spy:
            def __init__(self, transport, context, **kw):
                made.update(kw)

        import voice_gateway.ws_server as mod

        original = mod.CallSession
        mod.CallSession = Spy
        try:
            mod._make_session(
                WsConnection(FakeServerConn()),
                object(),
                object(),
                type("R", (), {"handle_dtmf": None})(),
                ws_server.CallContext(
                    call_uuid="u", channel_id="c", caller_number="app",
                    direction="inbound",
                ),
            )
        finally:
            mod.CallSession = original
        assert made["greeting"] == ""


# ── 回拨播报（M6）────────────────────────────────────────


def _announcement(task_id="t-1", *, status="done", text="改完了三个文件。", session="s1"):
    return PendingAnnouncement(
        task_id=task_id, status=status, announcement=text,
        instruction="干活", agent_session_id=session,
    )


def _report_client(fake, tasks, broker=None):
    """接好了「能出声」那根线的 AppClient —— 真实链路上是 CallSession.report。"""
    client = AppClient(WsConnection(fake), tasks, broker or ReportBroker())
    spoken: list[str] = []

    async def report(text, after=None):
        spoken.append(text)
        if after is not None:
            await after()

    client.on_report = report
    return client, spoken


class TestReportRinging:
    async def test_a_report_frame_carries_everything_the_app_needs(self):
        fake = FakeServerConn()
        client, _ = _report_client(fake, FakeTasks())
        await client.send_report(_announcement(status="needs_confirm", text="要我 curl 吗？"))
        assert fake.text_frames[0] == {
            "type": "report",
            "session_id": "s1",
            "task_id": "t-1",
            "text": "要我 curl 吗？",
            # 权限请求和回合结束走同一套通知，kind 就是任务状态
            "kind": "needs_confirm",
        }

    async def test_a_connection_without_audio_cannot_report(self):
        client = AppClient(WsConnection(FakeServerConn()), FakeTasks())
        assert client.can_report is False
        assert await client.play_report(_announcement()) is False

    async def test_accepting_speaks_the_script_and_marks_it_announced(self):
        """销账挂在「念完」上：没念出来就不许销账，否则用户永远听不到它。"""
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        client, spoken = _report_client(fake, tasks)
        await client.play_report(_announcement())
        assert spoken == ["改完了三个文件。 汇报完毕。"]
        assert tasks.marked == ["t-1"]

    async def test_playing_binds_to_the_reports_own_session(self):
        """接听之后看到的该是那件事的终端页，而不是上次停留的那一页。"""
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1"), _session("s2")], {"s2": [_event(1)]})
        client, _ = _report_client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        fake.sent.clear()

        await client.play_report(_announcement(session="s2"))
        assert client.agent_session_id == "s2"
        assert fake.text_frames[0]["type"] == "session_event"
        assert fake.text_frames[0]["bound"] is True

    async def test_a_missing_session_still_speaks(self):
        """听见结果比看对页面重要。"""
        fake = FakeServerConn()
        tasks = FakeTasks()
        client, spoken = _report_client(fake, tasks)
        assert await client.play_report(_announcement(session="没有这个会话")) is True
        assert spoken == ["改完了三个文件。 汇报完毕。"]

    async def test_report_accept_wins_the_race_through_the_broker(self):
        broker = ReportBroker()
        fake = FakeServerConn()
        client, spoken = _report_client(fake, FakeTasks(), broker)

        item = _announcement()
        ring = asyncio.create_task(broker.ring(item, [client], timeout=1.0))
        await asyncio.sleep(0)
        await client.handle_control({"type": "report_accept", "task_id": "t-1"})
        assert await ring is True
        assert spoken == ["改完了三个文件。 汇报完毕。"]

    async def test_report_decline_ends_the_ring(self):
        broker = ReportBroker()
        fake = FakeServerConn()
        client, spoken = _report_client(fake, FakeTasks(), broker)

        ring = asyncio.create_task(broker.ring(_announcement(), [client], timeout=5.0))
        await asyncio.sleep(0)
        await client.handle_control({"type": "report_decline", "task_id": "t-1"})
        assert await ring is False
        assert spoken == []
        assert [f["type"] for f in fake.text_frames][-1] == "report_taken"

    async def test_report_taken_tells_the_other_connections_why(self):
        broker = ReportBroker()
        mac_conn, phone_conn = FakeServerConn(), FakeServerConn()
        mac, _ = _report_client(mac_conn, FakeTasks(), broker)
        phone, phone_spoken = _report_client(phone_conn, FakeTasks(), broker)

        ring = asyncio.create_task(
            broker.ring(_announcement(), [mac, phone], timeout=1.0)
        )
        await asyncio.sleep(0)
        await phone.handle_control({"type": "report_accept", "task_id": "t-1"})
        assert await ring is True

        taken = [f for f in mac_conn.text_frames if f["type"] == "report_taken"]
        assert taken == [{"type": "report_taken", "task_id": "t-1", "reason": "taken"}]
        assert phone_spoken == ["改完了三个文件。 汇报完毕。"]
        assert [f for f in phone_conn.text_frames if f["type"] == "report_taken"] == []


class TestPlayedReportsAreFullScripts:
    """WS 回拨念的稿子要和电话回拨是同一份规则（M6 验收报的坑）。

    之前 ``play_report`` 直接把 ``item.announcement`` 原文念出去：没有
    「汇报完毕」结束语，用户听完一段完工汇报分不清是念完了还是断线了；
    等待类（needs_confirm/needs_plan/needs_choice）也没有拼按键提示，用户
    压根不知道该按哪个数字。这两件事电话回拨（``__main__._opening``）一直
    都做，现在通过 ``dialog.render_announcement`` 两边共用同一份实现。
    """

    async def test_a_terminal_report_ends_with_the_sign_off(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        client, spoken = _report_client(fake, tasks)
        await client.play_report(_announcement(text="改完了三个文件。"))
        assert spoken == ["改完了三个文件。 汇报完毕。"]

    async def test_a_pending_confirm_includes_the_hotkey_prompt(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        client, spoken = _report_client(fake, tasks)
        await client.play_report(
            _announcement(status="needs_confirm", text="要我 curl 一下吗？")
        )
        assert "要我 curl 一下吗？" in spoken[0]
        # App 路径只说决定用的三个键（2026-09-28 晚）：批准只认按键。
        assert "按 1 批准，按 2 拒绝，按 5 以后都自动批准。" in spoken[0]
        assert "听进度" not in spoken[0]
        assert spoken[0].endswith("汇报完毕。")


class TestColdStartReport:
    """Bark 通知点开、URL scheme 唤起：那时响铃早过期了，播报稿还在队列里。"""

    async def test_hello_can_carry_an_open_report(self):
        conn = WsConnection(FakeServerConn([
            json.dumps({"type": "hello", "open_report": {"task_id": "t-7"}})
        ]))
        await conn.handshake("")
        assert conn.open_report == "t-7"

    async def test_a_bare_string_also_works(self):
        conn = WsConnection(FakeServerConn([
            json.dumps({"type": "hello", "open_report": "t-8"})
        ]))
        await conn.handshake("")
        assert conn.open_report == "t-8"

    async def test_no_open_report_is_none(self):
        conn = WsConnection(FakeServerConn([_hello()]))
        await conn.handshake("")
        assert conn.open_report is None

    async def test_accepting_without_a_live_ring_fetches_and_speaks(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        tasks.announcements = [_announcement("t-7", text="装好了。")]
        client, spoken = _report_client(fake, tasks)

        await client.accept_report("t-7")
        assert spoken == ["装好了。 汇报完毕。"]
        assert tasks.marked == ["t-7"]

    async def test_a_task_without_a_script_says_nothing(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        tasks.announcements = [_announcement("t-7", text="")]
        client, spoken = _report_client(fake, tasks)
        await client.accept_report("t-7")
        assert spoken == []

    async def test_an_empty_task_id_is_an_error_not_a_crash(self):
        fake = FakeServerConn()
        client, _ = _report_client(fake, FakeTasks())
        await client.handle_control({"type": "report_accept", "task_id": ""})
        assert fake.text_frames[0]["type"] == "error"


class TestReportPathIsTraceable:
    """「接了电话一声不吭」的三种病因，日志上得分得开（M7）。

    用户在 iPhone 上接听之后一句都没听到。这条路上每一步都可能是断点：
    report_accept 没到服务端、连接的语音链路还没起来、稿子是空的。
    以前只有最后一步留了一行日志，前两步是静默的 —— 一次真机往返换不到
    任何结论。
    """

    async def test_arrival_of_report_accept_is_always_logged(self):
        """第一个锚点：帧到底有没有到服务端。

        没有这一行的话，「App 没发出去」和「服务端收了但没念」在网关日志上
        都是一片空白。
        """
        from structlog.testing import capture_logs

        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        tasks.announcements = [_announcement("t-9", text="装好了。")]
        client, _ = _report_client(fake, tasks)

        with capture_logs() as logs:
            await client.handle_control({"type": "report_accept", "task_id": "t-9"})

        arrival = [e for e in logs if e["event"] == "收到 report_accept"]
        assert len(arrival) == 1
        assert arrival[0]["task"] == "t-9"
        assert arrival[0]["能出声"] is True
        assert arrival[0]["有响铃在等"] is False

    async def test_a_connection_that_cannot_speak_yet_says_so_on_accept(self):
        """语音链路还没起来时，接听当场就该有一行 warning。

        以前要一路走到 play_report 才发现，而那时 broker 可能已经把这条
        播报交给别人了 —— 日志上只剩一句没头没尾的「这条连接还不能出声」。
        """
        from structlog.testing import capture_logs

        fake = FakeServerConn()
        tasks = FakeTasks()
        tasks.announcements = [_announcement("t-9", text="装好了。")]
        # on_report 没接：语音链路还在握手
        client = AppClient(WsConnection(fake), tasks, ReportBroker())

        with capture_logs() as logs:
            await client.accept_report("t-9")

        assert "这条连接的语音链路还没起来，播报念不了" in [e["event"] for e in logs]

    async def test_an_empty_script_is_called_out_before_it_becomes_silence(self):
        """稿子是空的 → 接听之后一声不吭。这和「TTS 挂了」表现完全一样，
        所以要在合成之前就点破。"""
        from structlog.testing import capture_logs

        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        client, spoken = _report_client(fake, tasks)

        with capture_logs() as logs:
            await client.play_report(_announcement(text="   "))

        warn = [e for e in logs if e["event"].startswith("播报稿是空的")]
        assert warn, "空稿子必须自己喊出来"
        assert warn[0]["log_level"] == "warning"
        assert warn[0]["task"] == "t-1"
        assert warn[0]["原文长度"] == 0
        # 成稿不空（done 类会被补上「汇报完毕」）——用户听到的是一句没头没尾
        # 的「汇报完毕」，同样是 bug，所以这一行照样要打。
        assert spoken == ["汇报完毕。"]

    async def test_a_real_script_logs_its_length(self):
        """正常那一路也要留字数：和 App 那头收到的字节数一对，就知道断在哪。"""
        from structlog.testing import capture_logs

        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        client, _ = _report_client(fake, tasks)

        with capture_logs() as logs:
            await client.play_report(_announcement(text="改完了三个文件。"))

        start = [e for e in logs if e["event"] == "开始合成播报稿"][0]
        assert start["字数"] > 0


class TestBindGuard:
    """绑定地址与鉴权的开机自检。

    这道闸是随 launchd 托管一起加的：ws_server 从「手动起的临时进程」变成
    「开机自启的常驻服务」之后，对外监听 + 无 token 就等于把一个能给
    Claude Code 派活的接口长期敞给整个网段。宁可响亮地失败。
    """

    @pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost"])
    def test_loopback_needs_no_token(self, host):
        """只有本机连得上就不强求 token —— 本机联调不该被这道闸卡住。"""
        assert ws_server._insecure_bind_reason(host, "") is None

    @pytest.mark.parametrize(
        "host", ["0.0.0.0", "", "100.64.1.2", "::", "gateway.example.com"]
    )
    def test_public_bind_without_token_is_refused(self, host):
        reason = ws_server._insecure_bind_reason(host, "")
        assert reason is not None
        # 报错必须自带出路：只说「起不来」而不说改哪一行，等于没说
        assert "WS_AUTH_TOKEN" in reason
        assert "WS_HOST" in reason

    @pytest.mark.parametrize("host", ["0.0.0.0", "100.64.1.2"])
    def test_public_bind_with_token_is_fine(self, host):
        assert ws_server._insecure_bind_reason(host, "s3cret") is None

    def test_an_unparseable_host_counts_as_public(self):
        """主机名解析不了就按「对外」算 —— 拿不准的时候按危险处理。"""
        assert not ws_server._is_loopback("gateway.example.com")

    def test_main_refuses_before_entering_the_loop(self, monkeypatch, capsys):
        """拒绝要发生在进事件循环之前，退出码非 0（launchd 靠它知道服务失败了）。"""
        monkeypatch.setattr(ws_server.settings, "ws_host", "0.0.0.0")
        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "")
        monkeypatch.setattr(sys, "argv", ["ws_server"])

        def never_run(*args, **kwargs):
            raise AssertionError("拒绝启动却还是进了事件循环")

        monkeypatch.setattr(ws_server.asyncio, "run", never_run)

        with pytest.raises(SystemExit) as exc:
            ws_server.main()

        assert exc.value.code == 1
        # 指引走 stderr，托管时原样进 launchd 日志
        assert "WS_AUTH_TOKEN" in capsys.readouterr().err

    def test_main_proceeds_once_a_token_is_set(self, monkeypatch):
        """配置合规就照常往下走 —— 这道闸不能顺手拦住正常启动。"""
        monkeypatch.setattr(ws_server.settings, "ws_host", "0.0.0.0")
        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "s3cret")
        monkeypatch.setattr(sys, "argv", ["ws_server"])

        entered: list[bool] = []

        def fake_run(coro, *args, **kwargs):
            entered.append(True)
            coro.close()  # 不真跑，只确认走到了这一步

        monkeypatch.setattr(ws_server.asyncio, "run", fake_run)

        ws_server.main()
        assert entered == [True]


# ── 2026-09-28：持续通话的控制帧、花费上限的人话、status 带今日花费 ──


class TestCallFrames:
    async def test_call_start_and_end_become_events(self):
        from voice_gateway.transport import CallEnd, CallStart

        fake = FakeServerConn(
            [
                json.dumps({"type": "call_start"}),
                json.dumps({"type": "call_start", "greet": False}),
                json.dumps({"type": "call_end"}),
            ]
        )
        assert await _drain(fake) == [CallStart(greet=True), CallStart(greet=False), CallEnd()]

    async def test_the_protocol_table_lists_them(self):
        doc = ws_server.__doc__ or ""
        assert "call_start" in doc and "call_end" in doc and "call_state" in doc

    async def test_call_state_frame(self):
        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake))
        await notify(True, "speaking")
        assert fake.text_frames == [
            {"type": "call_state", "active": True, "phase": "speaking", "capabilities": ["mute", "client_asr", "client_tts", "images", "lang_en", "projects", "push_v1"]}
        ]

    async def test_client_reports_in_call_through_the_probe(self):
        client = _client(FakeServerConn(), FakeTasks())
        assert client.in_call is False
        client.call_probe = lambda: True
        assert client.in_call is True


class TestBudgetNotice:
    async def test_sends_a_chinese_error_frame_once_a_minute(self, monkeypatch):
        from voice_gateway.usage import ASR_CAP_MESSAGE, TTS_CAP_MESSAGE

        now = [100.0]
        monkeypatch.setattr(ws_server.time, "monotonic", lambda: now[0])
        fake = FakeServerConn()
        notice = ws_server.BudgetNotice(WsConnection(fake))
        await notice(ASR_CAP_MESSAGE)
        await notice(ASR_CAP_MESSAGE)
        await notice(TTS_CAP_MESSAGE)
        now[0] += 61
        await notice(ASR_CAP_MESSAGE)
        frames = fake.text_frames
        assert [f["message"] for f in frames] == [
            ASR_CAP_MESSAGE,
            TTS_CAP_MESSAGE,
            ASR_CAP_MESSAGE,
        ]
        assert all(f["type"] == "error" and f["code"] == "budget" for f in frames)


class TestStatusCarriesUsage:
    async def test_usage_block(self, monkeypatch):
        from voice_gateway import usage

        ledger = usage.UsageLedger(None, owner="t", asr_cap_seconds=3600, tts_cap_chars=20000)
        ledger.add_asr_seconds(192)
        ledger.add_tts_chars(1840)
        monkeypatch.setattr(usage, "_ledger", ledger)
        fake = FakeServerConn()
        await _client(fake, FakeTasks()).handle_control({"type": "status"})
        [frame] = fake.text_frames
        assert frame["usage"]["asr_seconds"] == 192
        assert frame["usage"]["tts_chars"] == 1840
        assert frame["usage"]["estimated_yuan"] == pytest.approx(1.16, abs=0.01)
        assert frame["usage"]["near_cap"] is False


class TestTalkInterruptFrame:
    """「按住打断」（2026-09-28）：帧、会话状态跟踪、停任务。"""

    async def test_talk_interrupt_becomes_an_event(self):
        from voice_gateway.transport import TalkInterrupt

        fake = FakeServerConn([json.dumps({"type": "talk_interrupt"})])
        assert await _drain(fake) == [TalkInterrupt()]

    async def test_the_protocol_table_lists_it(self):
        doc = ws_server.__doc__ or ""
        assert "talk_interrupt" in doc and "working" in doc

    async def test_client_tracks_the_bound_session_status(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1", status="running"), _session("s2")])
        client = _client(fake, tasks)
        changes: list[str | None] = []

        async def on_status():
            changes.append(client.agent_status)

        client.on_agent_status = on_status
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        assert client.agent_status == "running"

        # 别的会话变了不算
        await client.deliver(ServerEvent(seq=1, type="session", data={"id": "s2", "status": "waiting"}))
        assert client.agent_status == "running"
        await client.deliver(ServerEvent(seq=2, type="session", data={"id": "s1", "status": "waiting"}))
        assert client.agent_status == "waiting"
        await client.deliver(ServerEvent(seq=2, type="session", data={"id": "s1", "status": "waiting"}))
        assert changes == ["running", "waiting"], "只在变化时通知"

        await client.handle_control({"type": "session_close"})
        assert client.agent_status is None

    async def test_interrupt_cancels_the_bound_session(self):
        cancelled: list[str] = []

        class Tasks(FakeTasks):
            async def cancel_agent_session(self, agent_session_id):
                from voice_gateway.taskclient import SpokenReply

                cancelled.append(agent_session_id)
                return SpokenReply(spoken="好的，停下了。", task_id="t1", status="running")

        client = _client(FakeServerConn(), Tasks([_session("s1", status="running")]))
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        await client.interrupt_agent()
        assert cancelled == ["s1"]

    async def test_interrupt_without_a_session_does_nothing(self):
        client = _client(FakeServerConn(), FakeTasks())
        await client.interrupt_agent()  # 不抛


class TestCallStateCarriesAutoApprove:
    """通话状态栏在等批准时显示「自动批准已开」（2026-09-28 晚）。"""

    async def test_active_call_state_says_whether_auto_is_on(self):
        class Tasks(FakeTasks):
            async def auto_enabled(self):
                return True

        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake), Tasks())
        await notify(True, "waiting")
        assert fake.text_frames == [
            {
                "type": "call_state",
                "active": True,
                "phase": "waiting",
                "capabilities": ["mute", "client_asr", "client_tts", "images", "lang_en", "projects", "push_v1"],
                "auto_approve": True,
            }
        ]

    async def test_unknown_auto_state_is_left_out_not_made_up(self):
        class Tasks(FakeTasks):
            async def auto_enabled(self):
                raise TaskServerError("连不上")

        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake), Tasks())
        await notify(True, "listening")
        await notify(False, "listening")
        assert fake.text_frames == [
            {"type": "call_state", "active": True, "phase": "listening", "capabilities": ["mute", "client_asr", "client_tts", "images", "lang_en", "projects", "push_v1"]},
            {"type": "call_state", "active": False, "phase": "listening"},
        ]

    async def test_the_protocol_table_lists_waiting(self):
        doc = ws_server.__doc__ or ""
        assert "waiting" in doc and "auto_approve" in doc


class TestKeyFiveRefreshesTheBadge:
    """按 5 之后状态栏的「自动批准已开」立刻跟上——按键处理抛了也一样（2026-09-30）。

    用户报「开了再点没关掉」：服务端其实关了，网关解析回执抛了异常，
    ``refresh_call_state`` 排在异常之后没跑到，标记一直挂着「已开」。
    """

    @staticmethod
    def _wire(monkeypatch, router_cls):
        tasks = FakeTasks([_session("s1")])
        TestGreetingWaitsForTheSessionPage._wire(monkeypatch, tasks, script=[])
        inner = ws_server._make_session
        made: dict = {}

        def capture(*a, **kw):
            session = inner(*a, **kw)
            session.refreshes = 0

            async def refresh_call_state():
                session.refreshes += 1

            session.refresh_call_state = refresh_call_state
            made["session"] = session
            made["dtmf"] = kw["dtmf_handler"]
            return session

        monkeypatch.setattr(ws_server, "_make_session", capture)
        monkeypatch.setattr(ws_server, "DialogRouter", router_cls)
        return made

    async def test_a_failing_key_still_refreshes(self, monkeypatch):
        class Router:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            def take_decision(self):
                return None

            async def arm(self):
                return 0

            async def handle_dtmf(self, digit):
                raise TypeError("回执解析炸了")

        made = self._wire(monkeypatch, Router)
        await ws_server.run_session(WsConnection(FakeServerConn()))
        with pytest.raises(TypeError):
            await made["dtmf"]("5")
        assert made["session"].refreshes == 1

    async def test_each_press_refreshes(self, monkeypatch):
        class Router:
            def __init__(self, *a, **kw):
                self.agent_session_id = None
                self.on_agent_session = None

            def take_decision(self):
                return None

            async def arm(self):
                return 0

            async def handle_dtmf(self, digit):
                return "好，自动批准已关闭。"

        made = self._wire(monkeypatch, Router)
        await ws_server.run_session(WsConnection(FakeServerConn()))
        for _ in range(3):
            assert await made["dtmf"]("5") == "好，自动批准已关闭。"
        assert made["session"].refreshes == 3

    async def test_the_refreshed_frame_carries_the_new_value(self):
        """刷新帧每次现问 task-server：关掉之后下一帧就是 False，标记消失。"""
        state = {"on": True}

        class Tasks(FakeTasks):
            async def auto_enabled(self):
                return state["on"]

        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake), Tasks())
        await notify(True, "working")
        state["on"] = False
        await notify(True, "working")
        state["on"] = True
        await notify(True, "working")
        assert [f["auto_approve"] for f in fake.text_frames] == [True, False, True]


class TestInCallPreempt:
    def test_only_a_connection_that_can_speak_and_is_in_a_call_counts(self):
        class C:
            def __init__(self, can, call):
                self.can_report, self.in_call = can, call

        assert ws_server.in_call_now([C(True, True)]) is True
        assert ws_server.in_call_now([C(True, False), C(False, True)]) is False
        assert ws_server.in_call_now([]) is False


class TestPlayReportSettlesOnlyTheRoundItRead:
    async def test_mark_carries_the_status_that_was_read(self):
        seen: list[tuple[str, str | None]] = []

        class Tasks(FakeTasks):
            async def mark_announced(self, task_id, *, status=None):
                seen.append((task_id, status))

        fake = FakeServerConn()
        tasks = Tasks([_session("s1")])
        client, _spoken = _report_client(fake, tasks)
        await client.play_report(_announcement(status="needs_confirm", text="要我删吗？"))
        assert seen == [("t-1", "needs_confirm")]


class TestDiffFetch:
    """文件改动：transcript 里只走摘要，完整 diff 点了才取（2026-10-02）。"""

    FULL = {
        "session_id": "s1", "diff_id": "d1", "path": "src/a.py", "name": "a.py",
        "dir": "src/", "change": "modified", "added": 1, "removed": 1,
        "truncated": False, "omitted_rows": 0, "notebook": False,
        "rows": [["@", 3, 3, ""], ["-", 3, None, "old"], ["+", None, 3, "new"]],
    }

    async def test_fetch_uses_the_bound_session(self):
        fake = FakeServerConn()
        tasks = FakeTasks([_session("s1")])
        tasks.diffs[("s1", "d1")] = self.FULL
        client = _client(fake, tasks)
        await client.handle_control({"type": "session_open", "session_id": "s1"})
        fake.sent.clear()
        await client.handle_control({"type": "diff_fetch", "diff_id": "d1"})
        [frame] = fake.text_frames
        assert frame["type"] == "diff"
        assert frame["diff_id"] == "d1" and frame["rows"] == self.FULL["rows"]
        assert tasks.diff_calls == [("s1", "d1")]

    async def test_explicit_session_wins(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        tasks.diffs[("s7", "d1")] = self.FULL
        await _client(fake, tasks).handle_control(
            {"type": "diff_fetch", "diff_id": "d1", "session_id": "s7"}
        )
        assert fake.text_frames[0]["type"] == "diff" and "error" not in fake.text_frames[0]
        assert fake.text_frames[0]["session_id"] == "s7"

    async def test_a_missing_diff_answers_with_an_error_on_the_same_frame(self):
        fake = FakeServerConn()
        await _client(fake, FakeTasks()).handle_control(
            {"type": "diff_fetch", "diff_id": "gone", "session_id": "s1"}
        )
        [frame] = fake.text_frames
        assert frame == {"type": "diff", "diff_id": "gone", "error": "这份改动的详情已经不在了"}

    async def test_no_session_no_request(self):
        fake = FakeServerConn()
        tasks = FakeTasks()
        await _client(fake, tasks).handle_control({"type": "diff_fetch", "diff_id": "d1"})
        assert tasks.diff_calls == []
        assert fake.text_frames[0]["type"] == "diff" and fake.text_frames[0]["error"]

    async def test_diff_fetch_is_a_control_frame(self):
        from voice_gateway.ws_server import CONTROL_TYPES

        assert "diff_fetch" in CONTROL_TYPES

    async def test_file_diff_summary_rides_the_transcript_frame_untouched(self):
        fake = FakeServerConn()
        summary = {
            "diff_id": "d1", "name": "a.py", "added": 1, "removed": 1,
            "preview": [["-", 3, None, "old"], ["+", None, 3, "new"]], "has_full": True,
        }
        tasks = FakeTasks(
            [_session("s1")],
            {"s1": [{"seq": 1, "kind": "file_diff", "ts": "t", "task_id": "t1",
                     "payload": summary}]},
        )
        await _client(fake, tasks).handle_control({"type": "session_open", "session_id": "s1"})
        frames = [f for f in fake.text_frames if f["type"] == "transcript"]
        assert frames[0]["event"]["kind"] == "file_diff"
        assert frames[0]["event"]["payload"] == summary
