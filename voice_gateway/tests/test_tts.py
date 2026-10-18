# SPDX-License-Identifier: AGPL-3.0-only
"""TTS 客户端测试，重点是多句合成的收尾条件。

踩过的坑：在第一个 SentenceEnd 就收工，导致多句播报永远只念第一句 ——
表现为"汇报说到一半就没了"。对话回复大多是单句，所以这个 bug 一直没暴露，
直到回电播报念多句的项目汇报。
"""

from __future__ import annotations

import pytest

from voice_gateway.tts import SENTENCE_BOUNDARY, TtsClient, TtsError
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


def _event_frame(event: TtsEvent, payload: dict | None = None) -> bytes:
    return build(
        MessageType.FULL_SERVER_RESPONSE,
        json_payload(payload or {}),
        flags=Flags.WITH_EVENT,
        event=int(event),
        session_id="sess-1",
        compression=Compression.NONE,
    )


class ScriptedSocket:
    """按脚本回放服务端帧，并记录客户端发出的事件。"""

    def __init__(self, script: list[bytes]) -> None:
        self._script = list(script)
        self.sent_events: list[int] = []

    async def send(self, data: bytes) -> None:
        message = parse(data)
        if message.event is not None:
            self.sent_events.append(message.event)

    async def recv(self) -> bytes:
        if not self._script:
            raise AssertionError("脚本已耗尽：客户端读得比预期多")
        return self._script.pop(0)


@pytest.fixture
def client():
    c = TtsClient(Credentials("app", "token", "res"))
    return c


async def _collect(client, text="你好"):
    return [chunk async for chunk in client.synthesize(text)]


class TestMultiSentence:
    async def test_all_sentences_are_returned(self):
        """三句话的播报必须全念完，不能在第一个 SentenceEnd 就停。"""
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _event_frame(TtsEvent.TTS_SENTENCE_START),
                _audio_frame(b"\x01" * 100),
                _event_frame(TtsEvent.TTS_SENTENCE_END),
                _event_frame(TtsEvent.TTS_SENTENCE_START),
                _audio_frame(b"\x02" * 100),
                _event_frame(TtsEvent.TTS_SENTENCE_END),
                _event_frame(TtsEvent.TTS_SENTENCE_START),
                _audio_frame(b"\x03" * 100),
                _event_frame(TtsEvent.TTS_SENTENCE_END),
                _event_frame(TtsEvent.SESSION_FINISHED),
            ]
        )
        chunks = await _collect(client, "第一句。第二句。第三句。")

        assert len(chunks) == 3, "三句话应该拿到三段音频"
        assert b"".join(chunks) == b"\x01" * 100 + b"\x02" * 100 + b"\x03" * 100

    async def test_single_sentence_still_works(self):
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _audio_frame(b"\x07" * 50),
                _event_frame(TtsEvent.TTS_SENTENCE_END),
                _event_frame(TtsEvent.SESSION_FINISHED),
            ]
        )
        assert b"".join(await _collect(client)) == b"\x07" * 50

    async def test_session_finished_ends_the_stream(self):
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _audio_frame(b"\x01" * 10),
                _event_frame(TtsEvent.SESSION_FINISHED),
                # 脚本到此为止；再读一帧就会 AssertionError
            ]
        )
        await _collect(client)

    async def test_sentence_boundaries_are_not_audio(self):
        """句子边界只是内部标记，不该被当成音频推给电话。"""
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _audio_frame(b"\x01" * 10),
                _event_frame(TtsEvent.TTS_SENTENCE_END),
                _event_frame(TtsEvent.SESSION_FINISHED),
            ]
        )
        chunks = await _collect(client)
        assert SENTENCE_BOUNDARY not in chunks, "边界标记只在内部用，不能混进音频流"
        assert chunks == [b"\x01" * 10]


class TestProtocolOrder:
    async def test_finish_session_is_sent_before_reading_audio(self):
        """不发 FinishSession 服务端会一直等后续文本，永远不发 SessionFinished。"""
        client = TtsClient(Credentials("a", "b", "c"))
        socket = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _audio_frame(b"\x01" * 10),
                _event_frame(TtsEvent.SESSION_FINISHED),
            ]
        )
        client._ws = socket
        await _collect(client)

        assert TtsEvent.START_SESSION in socket.sent_events
        assert TtsEvent.TASK_REQUEST in socket.sent_events
        assert TtsEvent.FINISH_SESSION in socket.sent_events
        # 顺序：开会话 → 给文本 → 收工
        assert socket.sent_events.index(TtsEvent.TASK_REQUEST) < socket.sent_events.index(
            TtsEvent.FINISH_SESSION
        )


class TestFailures:
    async def test_blank_text_synthesizes_nothing(self):
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket([])
        assert await _collect(client, "   ") == []

    async def test_session_failed_is_raised(self):
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _event_frame(TtsEvent.SESSION_FAILED, {"error": "voice not allowed"}),
            ]
        )
        with pytest.raises(TtsError, match="会话失败"):
            await _collect(client)

    async def test_a_rejected_request_is_not_retried(self):
        """服务端明确拒绝时不该重连重试 —— 同样的请求重来还是会被拒。

        只有连接层面的故障才值得重试，见 test_tts_reconnect.py。
        """
        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = ScriptedSocket(
            [
                _event_frame(TtsEvent.SESSION_STARTED),
                _event_frame(TtsEvent.SESSION_FAILED, {"error": "voice not allowed"}),
            ]
        )
        connects = 0

        async def counting_connect() -> None:
            nonlocal connects
            connects += 1

        client.connect = counting_connect  # type: ignore[method-assign]

        with pytest.raises(TtsError):
            await _collect(client)
        assert connects == 0, "被拒绝的请求不该触发重连"

    async def test_no_connection_is_established_on_demand(self):
        """没有连接时自己连回来，而不是抛"尚未连接"。

        旧行为会让回电播报一个字都出不来 —— `say()` 把异常吞掉只记一行日志，
        用户那头就是"汇报中途结束"。
        """
        client = TtsClient(Credentials("a", "b", "c"))

        async def fake_connect() -> None:
            client._ws = ScriptedSocket(
                [
                    _event_frame(TtsEvent.SESSION_STARTED),
                    _audio_frame(b"\x09" * 40),
                    _event_frame(TtsEvent.TTS_SENTENCE_END),
                    _event_frame(TtsEvent.SESSION_FINISHED),
                ]
            )

        client.connect = fake_connect  # type: ignore[method-assign]

        assert b"".join(await _collect(client)) == b"\x09" * 40


class TestResponseTimeout:
    """等多久算「服务端不吐音频了」。

    实测首包最慢一次 11.31 秒，发生在通话第 100 秒 —— 通话正常、RTP 正常，
    就是没人说话。默认 15 秒意味着最坏情况下用户要听 15 秒静默才等到重连，
    重连后还要再等一次首包。电话里 15 秒静默和掉线没有区别。
    """

    def test_the_default_is_short_enough_for_a_phone_call(self):
        from voice_gateway.config import Settings

        assert Settings().volc_tts_response_timeout <= 8.0

    def test_the_client_default_matches_the_configured_default(self):
        """两处默认值漂移的话，改了配置却没生效，最难查。"""
        from voice_gateway.config import Settings

        client = TtsClient(Credentials("a", "b", "c"))
        assert client._response_timeout == Settings().volc_tts_response_timeout
