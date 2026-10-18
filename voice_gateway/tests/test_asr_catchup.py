# SPDX-License-Identifier: AGPL-3.0-only
"""上行时间轴补齐测试。

实测：53.5 秒的通话只收到 49.6 秒音频，缺口与服务端落后量几乎完全吻合。
最可能是手机侧静音抑制 —— 不说话时不发 RTP。后果是端点检测拿不到它赖以
判停的静音，一句话说完了服务端却一直在等。
"""

from __future__ import annotations

import time

import pytest

from voice_gateway.asr import UPLINK_CHUNK_MS, AsrSession
from voice_gateway.constants import SAMPLE_RATE, SAMPLE_WIDTH
from voice_gateway.volc_protocol import Credentials, parse

CHUNK = SAMPLE_RATE * SAMPLE_WIDTH * UPLINK_CHUNK_MS // 1000


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    def payloads(self) -> list[bytes]:
        return [parse(raw).payload for raw in self.sent]

    @property
    def sent_ms(self) -> int:
        return sum(len(p) for p in self.payloads()) // (SAMPLE_RATE * SAMPLE_WIDTH // 1000)


@pytest.fixture
def session():
    s = AsrSession(Credentials("app", "token", "res"))
    s._ws = FakeSocket()
    return s


class TestCatchUp:
    async def test_no_padding_when_audio_keeps_up(self, session):
        """音频跟得上时不该无中生有地插静音。"""
        session._first_audio_at = time.monotonic()
        for _ in range(5):
            await session.feed(b"\x01" * CHUNK)

        assert all(set(p) != {0} for p in session._ws.payloads())

    async def test_pads_when_audio_falls_behind(self, session):
        """假装已经过去 2 秒但只喂了 100ms，缺口应被静音补上。"""
        session._first_audio_at = time.monotonic() - 2.0
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)

        payloads = session._ws.payloads()
        assert any(set(p) == {0} for p in payloads), "缺口没有被补齐"

    async def test_padding_roughly_closes_the_gap(self, session):
        session._first_audio_at = time.monotonic() - 2.0
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)
        await session.finish()

        # 送出的音频总时长应接近 2 秒，而不是只有喂进去的 200ms
        assert session._ws.sent_ms >= 1500

    async def test_tolerates_normal_jitter(self, session):
        """网络抖动带来的小幅波动不该触发补齐，否则会凭空拉长音频。"""
        session._first_audio_at = time.monotonic() - (UPLINK_CHUNK_MS / 1000)
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)

        assert all(set(p) != {0} for p in session._ws.payloads())

    async def test_padding_is_silence_not_noise(self, session):
        session._first_audio_at = time.monotonic() - 3.0
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)

        padded = [p for p in session._ws.payloads() if set(p) == {0}]
        assert padded, "应该有静音片"
        assert all(len(p) == CHUNK for p in padded)

    async def test_no_padding_before_the_first_frame(self, session):
        """通话刚接通、还没收到任何音频时不该补 —— 没有基准时刻。"""
        assert session._first_audio_at is None
        await session._catch_up()
        assert session._ws.sent == []

    async def test_no_padding_without_a_socket(self, session):
        session._first_audio_at = time.monotonic() - 5.0
        session._ws = None
        await session._catch_up()  # 不该抛异常

    async def test_sent_ms_tracks_everything_sent(self, session):
        session._first_audio_at = time.monotonic()
        for _ in range(4):
            await session.feed(b"\x01" * CHUNK)
        await session.finish()
        assert session._sent_ms == session._ws.sent_ms
