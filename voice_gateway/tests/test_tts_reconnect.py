# SPDX-License-Identifier: AGPL-3.0-only
"""TTS 断线重连测试。

真实故障：回电播报念到一半没声了，之后这通电话再也说不出话。日志里是

    TtsError: 尚未连接
    TtsError: 合成过程中连接关闭

`CallSession.say` 把异常吞掉只记一行日志，所以用户那头听到的就是"汇报中途
就结束"，而且**这通电话后面每一次开口都会继续失败** —— 旧代码在出错后既不
把废掉的连接置空也不重连，坏连接会一直留到挂断。

ASR 早就有重连（见 test_asr_reconnect.py），TTS 一直没有。这组测试补上。
"""

from __future__ import annotations

import pytest
import websockets

from voice_gateway.tts import TtsClient, TtsError
from voice_gateway.volc_protocol import (
    Compression,
    Credentials,
    Flags,
    MessageType,
    Serialization,
    TtsEvent,
    build,
    json_payload,
    parse,
)


def _audio_frame(payload: bytes) -> bytes:
    return build(
        MessageType.AUDIO_ONLY_RESPONSE,
        payload,
        serialization=Serialization.NONE,
        compression=Compression.NONE,
    )


def _event_frame(event: TtsEvent) -> bytes:
    return build(
        MessageType.FULL_SERVER_RESPONSE,
        json_payload({}),
        flags=Flags.WITH_EVENT,
        event=int(event),
        session_id="sess",
        compression=Compression.NONE,
    )


def _good_script(marker: bytes) -> list[bytes]:
    return [
        _event_frame(TtsEvent.SESSION_STARTED),
        _audio_frame(marker * 100),
        _event_frame(TtsEvent.TTS_SENTENCE_END),
        _event_frame(TtsEvent.SESSION_FINISHED),
    ]


class ScriptedSocket:
    """按脚本回放服务端帧；脚本里放一个异常实例就在那一步抛出来。"""

    def __init__(self, script: list) -> None:
        self._script = list(script)
        self.sent_events: list[int] = []
        self.closed = False

    async def send(self, data: bytes) -> None:
        message = parse(data)
        if message.event is not None:
            self.sent_events.append(message.event)

    async def recv(self) -> bytes:
        if not self._script:
            raise AssertionError("脚本已耗尽：客户端读得比预期多")
        item = self._script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def close(self) -> None:
        self.closed = True


def _dropped() -> Exception:
    return websockets.exceptions.ConnectionClosedError(None, None)


def _wire(client: TtsClient, sockets: list[ScriptedSocket]) -> list[ScriptedSocket]:
    """让 connect() 依次换上给定的假连接，不碰网络。"""
    handed_out: list[ScriptedSocket] = []

    async def fake_connect() -> None:
        socket = sockets.pop(0)
        handed_out.append(socket)
        client._ws = socket

    client.connect = fake_connect  # type: ignore[method-assign]
    return handed_out


async def _collect(client: TtsClient, text: str = "汇报内容。") -> bytes:
    return b"".join([chunk async for chunk in client.synthesize(text)])


class TestReconnect:
    async def test_reconnects_when_there_is_no_connection(self):
        """`_ws` 是 None 时应当自己连回来，而不是抛"尚未连接"。

        这正是线上那次播报一个字都没出来的原因。
        """
        client = TtsClient(Credentials("a", "b", "c"))
        _wire(client, [ScriptedSocket(_good_script(b"\x01"))])

        assert await _collect(client) == b"\x01" * 100

    async def test_retries_on_a_dropped_connection(self):
        """连接在合成过程中断掉，重连一次后应当拿到完整音频。"""
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket([_dropped()])
        handed_out = _wire(client, [ScriptedSocket(_good_script(b"\x02"))])

        assert await _collect(client) == b"\x02" * 100
        assert len(handed_out) == 1, "应该重连了一次"

    async def test_broken_connection_is_discarded(self):
        """废掉的连接不能留着继续用 —— 否则这通电话后面每次开口都失败。"""
        client = TtsClient(Credentials("a", "b", "c"))
        dead = ScriptedSocket([_dropped()])
        client._ws = dead
        _wire(client, [ScriptedSocket(_good_script(b"\x03"))])

        await _collect(client)

        assert client._ws is not dead, "坏连接应当被换掉"

    async def test_gives_up_after_the_retry_limit(self):
        """一直连不上就得报错，不能无限重试把整通电话吊死。"""
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket([_dropped()])
        _wire(client, [ScriptedSocket([_dropped()]) for _ in range(10)])

        with pytest.raises(TtsError):
            await _collect(client)

    async def test_a_stale_frame_from_the_previous_sentence_is_retried(self):
        """连接复用留下的脏帧不能让这一段话彻底消失。

        实测日志：``TtsError: 期待 {SESSION_STARTED}，实际收到事件 352``
        （352 = TTS_RESPONSE）。一个 websocket 要念很多句，上一句若提前收工
        （播放被打断、上层抛异常），剩下的音频帧还留在 socket 里，下一句的
        握手就会先读到它。

        这是**连接脏了**，不是服务端拒绝 —— 扔掉重连就好。旧代码把它归成
        不可重试的 ``TtsError``，于是这一段一个字都没念，用户听到的就是
        "播报中途没声音了"。
        """
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket([_event_frame(TtsEvent.TTS_RESPONSE)])
        handed_out = _wire(client, [ScriptedSocket(_good_script(b"\x04"))])

        assert await _collect(client) == b"\x04" * 100
        assert len(handed_out) == 1, "应该扔掉脏连接重连了一次"

    async def test_a_server_refusal_is_still_not_retried(self):
        """边界另一侧：服务端明确拒绝时重试纯属浪费时间。

        音色没开通、参数不对这类，重来一遍还是会被拒。上一条测试放宽的是
        「连接脏了」，不能顺手把这一类也放进去。
        """
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _event_frame(TtsEvent.SESSION_FAILED),
            ]
        )
        handed_out = _wire(client, [ScriptedSocket(_good_script(b"\x05"))])

        with pytest.raises(TtsError):
            await _collect(client)
        assert handed_out == [], "服务端拒绝不该触发重连"

    async def test_a_discarded_connection_is_not_reported_as_connected(self):
        client = TtsClient(Credentials("a", "b", "c"))
        assert not client.is_connected

        client._ws = ScriptedSocket([_dropped()])
        _wire(client, [ScriptedSocket([_dropped()]) for _ in range(10)])
        with pytest.raises(TtsError):
            await _collect(client)

        assert not client.is_connected, "重试用尽后不该留着一个废连接"
