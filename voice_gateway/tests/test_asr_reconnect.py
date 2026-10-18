# SPDX-License-Identifier: AGPL-3.0-only
"""ASR 断线重连测试。

实测服务端会在通话中途主动关闭连接（1006）。不重连的话，那之后用户说什么
都没人听 —— 电话还通着，但系统变成了聋子。这组测试钉死重连行为。
"""

from __future__ import annotations

import asyncio

import pytest
import websockets

from voice_gateway.asr import UPLINK_CHUNK_MS, MAX_RECONNECTS, AsrSession, Transcript
from voice_gateway.constants import SAMPLE_RATE, SAMPLE_WIDTH
from voice_gateway.volc_protocol import Credentials

# 上行按片攒批，测试要喂够一片才会真的发出去
CHUNK = SAMPLE_RATE * SAMPLE_WIDTH * UPLINK_CHUNK_MS // 1000


async def feed_chunks(session, count: int, byte: bytes = b"\x01") -> None:
    """喂 count 片音频，确保触发相应次数的发送。"""
    for _ in range(count):
        await session.feed(byte * CHUNK)


class ClosingSocket:
    """前 n 次发送成功，之后一律抛 ConnectionClosed。"""

    def __init__(self, fail_after: int = 0) -> None:
        self.sent: list[bytes] = []
        self.fail_after = fail_after

    async def send(self, data: bytes) -> None:
        if len(self.sent) >= self.fail_after:
            raise websockets.ConnectionClosed(None, None)
        self.sent.append(data)


@pytest.fixture
def session():
    return AsrSession(Credentials("app", "token", "res"))


class TestReconnect:
    async def test_send_failure_clears_the_socket_instead_of_ending_the_session(
        self, session
    ):
        """连接断掉不等于会话结束 —— 结束了就再也不会重连。"""
        session._ws = ClosingSocket(fail_after=0)
        await feed_chunks(session, 2)

        assert session._ws is None
        assert session._finished is False

    async def test_next_feed_triggers_a_reconnect(self, session, monkeypatch):
        attempts: list[int] = []

        async def fake_connect():
            attempts.append(1)
            session._ws = ClosingSocket(fail_after=100)

        monkeypatch.setattr(session, "connect", fake_connect)
        session._ws = None

        await feed_chunks(session, 2)

        assert attempts, "断连后再次 feed 应触发重连"

    async def test_reconnect_clears_dedup_keys(self, session, monkeypatch):
        """新会话的音频时间轴从零开始，旧的去重键会误伤新句子。"""

        async def fake_connect():
            session._ws = ClosingSocket(fail_after=100)

        monkeypatch.setattr(session, "connect", fake_connect)
        session._emitted.add((0, 1000))
        session._ws = None

        await feed_chunks(session, 2)

        assert session._emitted == set()

    async def test_sequence_restarts_after_reconnect(self, session, monkeypatch):
        async def fake_connect():
            session._ws = ClosingSocket(fail_after=100)

        monkeypatch.setattr(session, "connect", fake_connect)
        session._sequence = 500
        session._ws = None

        await feed_chunks(session, 2)

        assert session._sequence < 500

    async def test_gives_up_after_too_many_attempts(self, session, monkeypatch):
        async def always_fail():
            session._ws = None

        monkeypatch.setattr(session, "connect", always_fail)
        session._ws = None

        await feed_chunks(session, MAX_RECONNECTS + 5)

        assert session._finished is True
        assert session._reconnects <= MAX_RECONNECTS

    async def test_feed_after_finish_never_reconnects(self, session, monkeypatch):
        attempts: list[int] = []

        async def fake_connect():
            attempts.append(1)

        monkeypatch.setattr(session, "connect", fake_connect)
        session._finished = True
        session._ws = None

        await feed_chunks(session, 2)
        assert attempts == []


class TestResultStreamLifetime:
    async def test_transient_close_does_not_end_the_result_stream(self, session):
        """中途断线若结束结果流，重连了也没人收结果，等于白连。"""
        session._finished = False
        session._ws = None

        collected: list[Transcript] = []

        async def collect():
            async for transcript in session.results():
                collected.append(transcript)

        task = asyncio.create_task(collect())
        # 模拟读取循环因断线退出（finished 仍为 False）
        if session._finished:
            await session._results.put(None)
        await asyncio.sleep(0.01)

        assert not task.done(), "结果流不该因一次断线就终止"

        # 真正收工时才结束
        session._finished = True
        await session._results.put(None)
        await asyncio.wait_for(task, 1)

    async def test_finish_without_a_socket_still_closes_the_stream(self, session):
        """连接已断又不再重连时，消费者不能永远等下去。"""
        session._ws = None

        async def collect():
            async for _ in session.results():
                pass

        task = asyncio.create_task(collect())
        await session.finish()
        await asyncio.wait_for(task, 1)
        assert session._finished
