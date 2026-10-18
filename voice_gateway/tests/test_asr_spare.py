# SPDX-License-Identifier: AGPL-3.0-only
"""备用 ASR 连接 + 等定稿按积压多等（2026-10-03 第二轮）。

实测火山 v3 bigmodel_async：发了配置包不送音频 8.4 秒回 45000081；只握手不发配置包
90 秒以上不断。慢的是握手（真机 1.5~5 秒），所以备用连接只握手：不开请求、不送音频、
不喂静音；放久了扔掉（持续通话里换一条新的）。
"""

from __future__ import annotations

import asyncio

import pytest
from test_asr_utterance import CHUNK, FakeSocket, _app_session
from websockets.protocol import State

from voice_gateway import asr as asr_mod
from voice_gateway.volc_protocol import MessageType, parse


class Made(list):
    delay: dict


@pytest.fixture
def sockets(monkeypatch):
    made = Made()
    delay = {"s": 0.0}

    async def fake_connect(url, additional_headers=None, max_size=None, **_kw):
        if delay["s"]:
            await asyncio.sleep(delay["s"])
        socket = FakeSocket()
        made.append(socket)
        return socket

    monkeypatch.setattr(asr_mod.websockets, "connect", fake_connect)
    made.delay = delay
    return made


def _kinds(socket: FakeSocket) -> list[MessageType]:
    return [parse(raw).type for raw in socket.sent]


class TestSpare:
    async def test_prewarm_only_handshakes_and_the_next_request_uses_it(self, sockets):
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.01)
            assert len(sockets) == 1
            assert sockets[0].sent == [], "备用连接只握手：配置包、音频一个字节都不发"
            await asr.begin_utterance()
            assert len(sockets) == 1, "开请求用的就是那条备用连接，没再握一次"
            assert _kinds(sockets[0]) == [MessageType.FULL_CLIENT_REQUEST]
            await asr.feed(b"\x01" * CHUNK * 2)
            await asr.end_utterance()

    async def test_request_waits_for_a_spare_that_is_still_handshaking(self, sockets):
        sockets.delay["s"] = 0.1
        async with _app_session() as asr:
            asr.prewarm("通话开始")
            await asyncio.sleep(0.05)
            await asr.begin_utterance()
            assert len(sockets) == 1, "握到一半的那条先握好就用它，同时另握的那条撤掉（没握成）"

    async def test_a_stale_spare_is_dropped_without_sending_silence(self, sockets, monkeypatch):
        monkeypatch.setattr(asr_mod, "SPARE_MAX_AGE", 0.05)
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.15)
            assert sockets[0].closed and sockets[0].sent == []
            assert len(sockets) == 1, "按住说话：放久了就扔，不自己再握"
            await asr.begin_utterance()
            assert len(sockets) == 2

    async def test_keep_warm_renews_a_stale_spare_silently(self, sockets, monkeypatch):
        monkeypatch.setattr(asr_mod, "SPARE_MAX_AGE", 0.05)
        async with _app_session() as asr:
            asr.keep_warm = True
            asr.prewarm("通话开始")
            await asyncio.sleep(0.13)
            assert len(sockets) >= 2
            assert all(s.sent == [] for s in sockets), "换新的也只握手，从不送静音"
            assert all(s.closed for s in sockets[:-1])

    async def test_a_spare_closed_by_the_server_falls_back_to_a_fresh_handshake(self, sockets):
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.01)
            sockets[0].state = State.CLOSED
            await asr.begin_utterance()
            assert len(sockets) == 2
            assert _kinds(sockets[1]) == [MessageType.FULL_CLIENT_REQUEST]

    async def test_no_prewarm_when_the_budget_is_spent(self, sockets):
        class Spent:
            asr_cap_seconds = 1

            def asr_blocked(self):
                return True

        async with _app_session(usage=Spent()) as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.01)
        assert sockets == []

    async def test_closing_the_session_closes_the_spare(self, sockets):
        async with _app_session() as asr:
            asr.prewarm("进入会话")
            await asyncio.sleep(0.01)
        assert sockets[0].closed


class TestReservedRequest:
    async def test_reserved_number_is_used_when_the_request_opens(self, sockets):
        async with _app_session() as asr:
            first = asr.reserve_request()
            second = asr.reserve_request()
            assert (first, second) == (1, 2)
            await asr.begin_utterance(request=first)
            assert asr.request_no == 1
            await asr.end_utterance()
            await asr.begin_utterance(request=second)
            assert asr.request_no == 2
            await asr.end_utterance()
            await asr.begin_utterance()
            assert asr.request_no == 3


class TestFinalWait:
    def test_waits_longer_when_the_server_is_behind(self):
        asr = _app_session()
        assert asr.final_wait_seconds() == asr_mod.FINAL_RESULT_TIMEOUT
        asr._sent_ms, asr._server_ms = 4900, 0
        assert asr.final_wait_seconds() == pytest.approx(6.9)
        asr._sent_ms = 60000
        assert asr.final_wait_seconds() == asr_mod.FINAL_RESULT_MAX_WAIT
        asr._server_ms = 59800
        assert asr.final_wait_seconds() == pytest.approx(2.2)
