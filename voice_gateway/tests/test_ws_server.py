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

import pytest
import websockets
from websockets.asyncio.server import serve

from voice_gateway import ws_server
from voice_gateway.asr import Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.transport import AudioIn, DtmfIn, TalkEnd, TalkStart
from voice_gateway.ws_server import (
    WsConnection,
    WsProtocolError,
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


def _hello(token: str | None = None, device_token: str | None = None) -> str:
    msg: dict = {"type": "hello"}
    if token is not None:
        msg["token"] = token
    if device_token is not None:
        msg["device_token"] = device_token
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
                frame = await asyncio.wait_for(client.recv(), 5)
                assert json.loads(frame)["type"] == "error"
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
                assert client.close_code == 4001
        finally:
            server.close()
            await server.wait_closed()

        assert not ran, "握手没过却开了会话"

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
