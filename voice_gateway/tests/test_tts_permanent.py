# SPDX-License-Identifier: AGPL-3.0-only
"""TTS 永久性错误：额度用完 / 鉴权失败不重试、冷静期内不再合成、只出文字（2026-10-03）。

事故原件：``45000292 {"error":"quota exceeded for types: text_words_lifetime"}``——
以前它被当成普通合成失败，每条汇报重念三遍、三遍都白打一次火山，然后静默放弃。
"""

from __future__ import annotations

import struct

import pytest
import websockets
from websockets.datastructures import Headers
from websockets.http11 import Response

from voice_gateway import tts as tts_mod
from voice_gateway.tts import (
    TTS_QUOTA_MESSAGE,
    TtsClient,
    TtsError,
    TtsFatalError,
    TtsHealth,
    TtsSuspended,
    is_permanent_tts_error,
    resource_id_for_voice,
    tts_provider_label,
)
from voice_gateway.tts_cache import CachedTts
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

QUOTA = '{"error":"quota exceeded for types: text_words_lifetime"}'


def _error_frame(code: int, detail: str) -> bytes:
    body = detail.encode("utf-8")
    return (
        bytes([0x11, (MessageType.ERROR_RESPONSE << 4) | 0x00, 0x10, 0x00])
        + struct.pack(">I", code)
        + struct.pack(">I", len(body))
        + body
    )


def _event_frame(event: TtsEvent) -> bytes:
    return build(
        MessageType.FULL_SERVER_RESPONSE,
        json_payload({}),
        flags=Flags.WITH_EVENT,
        event=int(event),
        session_id="sess-1",
        compression=Compression.NONE,
    )


def _audio_frame(payload: bytes) -> bytes:
    return build(
        MessageType.AUDIO_ONLY_RESPONSE,
        payload,
        serialization=Serialization.NONE,
        compression=Compression.NONE,
    )


class ScriptedSocket:
    def __init__(self, script: list[bytes]) -> None:
        self._script = list(script)
        self.sent: list[int] = []

    async def send(self, data: bytes) -> None:
        message = parse(data)
        if message.event is not None:
            self.sent.append(message.event)

    async def recv(self) -> bytes:
        if not self._script:
            raise AssertionError("脚本已耗尽")
        return self._script.pop(0)

    async def close(self) -> None:
        pass


def _quota_script() -> list[bytes]:
    return [_event_frame(TtsEvent.SESSION_STARTED), _error_frame(45000292, QUOTA)]


def _ok_script() -> list[bytes]:
    return [
        _event_frame(TtsEvent.SESSION_STARTED),
        _audio_frame(b"\x01" * 40),
        _event_frame(TtsEvent.TTS_SENTENCE_END),
        _event_frame(TtsEvent.SESSION_FINISHED),
    ]


async def _collect(client, text="汇报正文"):
    return [chunk async for chunk in client.synthesize(text)]


def _client(health: TtsHealth, scripts: list[list[bytes]]):
    client = TtsClient(Credentials("a", "b", "seed-tts-2.0"), health=health)
    connects = []

    async def fake_connect() -> None:
        connects.append(1)
        client._ws = ScriptedSocket(scripts.pop(0))

    client.connect = fake_connect  # type: ignore[method-assign]
    return client, connects


class TestClassification:
    def test_quota_is_permanent(self):
        assert is_permanent_tts_error(45000292, f"[45000292] {QUOTA}")
        assert is_permanent_tts_error(None, "quota exceeded")

    def test_auth_is_permanent(self):
        assert is_permanent_tts_error(None, "HTTP 401 unauthorized")

    def test_other_rejections_are_not(self):
        """音色不对这种照旧是普通拒绝：误判成永久会让整个网关停十分钟。"""
        assert not is_permanent_tts_error(
            55000000, "resource ID is mismatched with speaker related resource"
        )
        assert not is_permanent_tts_error(None, "voice not allowed")

    def test_quota_message_is_the_banner_text(self):
        assert TTS_QUOTA_MESSAGE == "语音合成的额度用完了，去火山引擎控制台看一下。文字在 App 里能看到。"
        assert TtsFatalError(45000292, QUOTA).user_message == TTS_QUOTA_MESSAGE


class TestResourceForVoice:
    def test_v2_voice_uses_seed_tts_2(self):
        assert resource_id_for_voice("zh_female_xiaohe_uranus_bigtts") == "seed-tts-2.0"
        assert resource_id_for_voice("saturn_zh_female_cancan_tob") == "seed-tts-2.0"

    def test_v1_voice_stays_on_v1(self):
        """2.0 资源配 1.0 音色会被拒（55000000），所以 1.0 音色只能走 1.0 资源。"""
        assert resource_id_for_voice("zh_female_wanwanxiaohe_moon_bigtts") == "volc.service_type.10029"

    def test_default_voice_is_v2(self):
        from voice_gateway.config import Settings

        assert resource_id_for_voice(Settings.model_fields["volc_tts_voice_type"].default) == "seed-tts-2.0"
        assert resource_id_for_voice(tts_mod.DEFAULT_VOICE) == "seed-tts-2.0"

    def test_provider_label(self):
        assert tts_provider_label("seed-tts-2.0") == "豆包 2.0"
        assert tts_provider_label("volc.service_type.10029") == "豆包 1.0"
        assert tts_provider_label("whatever") is None


class TestClient:
    async def test_quota_is_fatal_and_not_retried(self):
        health = TtsHealth()
        client, connects = _client(health, [_quota_script()])
        with pytest.raises(TtsFatalError) as info:
            await _collect(client)
        assert info.value.code == 45000292
        assert connects == [1], "额度用完不该重连重试"
        assert health.state == "error"
        assert health.snapshot()["error"] == TTS_QUOTA_MESSAGE

    async def test_suspended_does_not_touch_volcano(self):
        health = TtsHealth()
        client, connects = _client(health, [_quota_script()])
        with pytest.raises(TtsFatalError):
            await _collect(client)
        first_error_at = health.last_error_at
        with pytest.raises(TtsSuspended) as info:
            await _collect(client, "下一条汇报")
        assert info.value.user_message == TTS_QUOTA_MESSAGE
        assert connects == [1], "冷静期里不该再连火山"
        assert health.last_error_at == first_error_at, "冷静期不能被自己往后推"

    async def test_tries_again_after_the_window_and_recovers(self):
        health = TtsHealth(retry_after=600.0)
        client, connects = _client(health, [_quota_script(), _ok_script()])
        with pytest.raises(TtsFatalError):
            await _collect(client)
        assert health.suspended()
        health.last_error_at -= 601
        assert not health.suspended()
        assert b"".join(await _collect(client)) == b"\x01" * 40
        assert health.state == "ok"
        assert health.snapshot()["error"] is None

    async def test_ordinary_rejection_is_still_plain_tts_error(self):
        health = TtsHealth()
        client, _ = _client(
            health,
            [[_event_frame(TtsEvent.SESSION_STARTED), _error_frame(55000000, "resource ID is mismatched")]],
        )
        with pytest.raises(TtsError) as info:
            await _collect(client)
        assert not isinstance(info.value, TtsFatalError)
        assert health.state == "unknown"

    async def test_without_health_nothing_is_suspended(self):
        """不传 health（单测、探测脚本）：报错照样是永久的，但不记、不拦。"""
        client, connects = _client(None, [_quota_script(), _quota_script()])  # type: ignore[arg-type]
        for _ in range(2):
            with pytest.raises(TtsFatalError):
                await _collect(client)
        assert connects == [1, 1]

    async def test_handshake_403_is_fatal(self, monkeypatch):
        health = TtsHealth()

        async def rejecting_connect(*_a, **_kw):
            raise websockets.InvalidStatus(Response(403, "Forbidden", Headers()))

        monkeypatch.setattr(tts_mod.websockets, "connect", rejecting_connect)
        client = TtsClient(Credentials("a", "b", "c"), health=health)
        with pytest.raises(TtsFatalError):
            await _collect(client)
        assert health.state == "error"


class FatalInner:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def synthesize(self, text):
        self.asked.append(text)
        raise TtsFatalError(45000292, QUOTA)
        yield b""  # pragma: no cover


class TestCachedTts:
    async def test_cached_phrase_still_plays_and_paid_part_raises_with_banner(self, tmp_path):
        from voice_gateway.dialog import REPORT_DONE

        inner = FatalInner()
        notices: list[str] = []

        async def on_fatal(message: str) -> None:
            notices.append(message)

        cached = CachedTts(inner, tmp_path, voice="v", speed_ratio=1.0, on_fatal=on_fatal)
        path = cached.path_for(REPORT_DONE)
        path.write_bytes(b"\x02" * 64)

        # 固定句命中缓存：照常播，一次火山都不打。
        assert b"".join([c async for c in cached.synthesize(REPORT_DONE)]) == b"\x02" * 64
        assert inner.asked == []

        # 汇报正文要合成：抛出来，人话交给横幅。
        with pytest.raises(TtsFatalError):
            async for _ in cached.synthesize(f"活干完了。{REPORT_DONE}"):
                pass
        assert notices == [TTS_QUOTA_MESSAGE]


class TestReportSettles:
    async def test_fatal_tts_settles_the_report_as_text_only(self):
        from test_report_retry import FailingTts
        from test_stale_report import Timeline, _plain_session

        session = _plain_session(Timeline(), FailingTts(TtsFatalError(45000292, QUOTA)))
        marked: list[int] = []

        async def mark():
            marked.append(1)

        spoken = await session.report("活干完了。", mark)
        assert spoken is True, "额度用完：只出文字，不重念"
        assert marked == [1], "文字已经在 transcript 里，照常销账"


class TestGatewayStatus:
    def test_status_carries_tts_health(self, monkeypatch):
        from voice_gateway import ws_server

        health = TtsHealth("seed-tts-2.0")
        health.note_fatal(TtsFatalError(45000292, QUOTA), now=1000.0)
        monkeypatch.setattr(ws_server, "TTS_HEALTH", health)
        snap = ws_server.gateway_health()["tts"]
        assert snap == {
            "state": "error",
            "provider": "豆包 2.0",
            "error": TTS_QUOTA_MESSAGE,
            "error_at": 1000,
        }

    async def test_tts_notice_uses_its_own_code(self):
        from test_ws_server import FakeServerConn

        from voice_gateway import ws_server
        from voice_gateway.ws_server import WsConnection

        fake = FakeServerConn()
        notice = ws_server.BudgetNotice(
            WsConnection(fake), code=ws_server.TTS_UNAVAILABLE_CODE, interval=300.0
        )
        await notice(TTS_QUOTA_MESSAGE)
        await notice(TTS_QUOTA_MESSAGE)
        assert [(f["code"], f["message"]) for f in fake.text_frames] == [
            ("tts_unavailable", TTS_QUOTA_MESSAGE)
        ]
