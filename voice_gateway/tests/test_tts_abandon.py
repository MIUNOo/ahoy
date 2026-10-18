# SPDX-License-Identifier: AGPL-3.0-only
"""中途放弃一次合成：那条 TTS 连接要扔掉，下一句新连（2026-09-29 第七轮）。

常驻日志：两次「TTS 首包 10.6 秒」都紧跟在一条「要你批准」被撤回之后。机制
（本文件第一组用真 websocket 的假火山服务复现）：

1. 撤回只停了往手机推，TTS 那条连接上那句话还挂着——服务端照样把剩下的音频
   一口气推过来；
2. 下一句复用这条连接，``StartSession`` 之后先读到上一句的 352 帧 → 判「连接脏了」、
   扔掉重连（这一步是 0 秒）；
3. 扔的时候 ``await ws.close()``：客户端接收队列早被残帧塞满、暂停了读 socket，
   服务端回的关闭帧读不到，干等 websockets 默认的 ``close_timeout`` 10 秒。

修法：合成被中途放弃（生成器被关掉 / 被取消）时当场把连接摘掉、后台关，下一句
直接新连；扔连接一律不等关闭握手。
"""

from __future__ import annotations

import asyncio
import time

import pytest
from fake_volc_tts import FakeVolcTts, Plan
from test_session_call import _settle
from test_stale_report import Timeline, _call, _plain_session, _until

from voice_gateway import tts as tts_module
from voice_gateway.dialog import DECISION_CONFIRM_ALLOW
from voice_gateway.session import ReportTopic
from voice_gateway.transport import CallStart, TalkInterrupt
from voice_gateway.tts import TtsClient
from voice_gateway.tts_cache import CachedTts
from voice_gateway.volc_protocol import Credentials

REQUEST = "任务需要你确认才能继续。执行命令 rm hello.txt。要我继续吗？"
REPORT = "hello 文件已经删掉了。"


def _plan(text: str) -> Plan:
    # 「要你批准」那句很长（撤回时一定还没推完）；别的句子短。
    if "确认" in text:
        return Plan(frames=400, frame_interval=0.001)
    return Plan(frames=20, frame_interval=0.001)


class Ledger:
    def __init__(self) -> None:
        self.chars: list[int] = []

    def add_tts_chars(self, n: int) -> None:
        self.chars.append(n)


@pytest.fixture
async def volc(monkeypatch):
    server = FakeVolcTts(plan=_plan)
    url = await server.start()
    monkeypatch.setattr(tts_module, "TTS_URL", url)
    yield server
    await server.aclose()


async def _first_byte(client, text: str) -> float:
    started = time.monotonic()
    first = None
    async for _ in client.synthesize(text):
        if first is None:
            first = time.monotonic() - started
    assert first is not None
    return first


async def _abandon_after(client, text: str, chunks: int = 3) -> None:
    gen = client.synthesize(text)
    n = 0
    async for _ in gen:
        n += 1
        if n >= chunks:
            break
    await gen.aclose()


class TestTtsClient:
    async def test_abandoned_sentence_drops_the_connection_and_next_is_fast(self, volc):
        client = TtsClient(Credentials("a", "b", "c"))
        await client.connect()
        await _abandon_after(client, REQUEST)
        assert client.abandoned == 1
        assert not client.is_connected, "中途放弃：那条连接当场摘掉"

        await asyncio.sleep(0.1)  # 撤回后紧跟的那句确认（走缓存）大约这么久
        first = await _first_byte(client, REPORT)

        assert first < 1.0, f"下一句首包 {first:.2f}s——又在等关旧连接了"
        assert volc.connections == 2, "下一句用的是新连接"
        # 新连接上只有干净的那一句，没有「读到残帧 → 重连重念」
        assert volc.texts() == [REQUEST, REPORT]
        await client.aclose()

    async def test_completed_sentences_keep_reusing_the_connection(self, volc):
        client = TtsClient(Credentials("a", "b", "c"))
        await _first_byte(client, REPORT)
        await _first_byte(client, REPORT)
        assert volc.connections == 1
        assert client.abandoned == 0
        await client.aclose()

    async def test_cancelled_while_waiting_for_the_first_byte(self, volc):
        """撤回时合成还卡在首包上（``_play_retractable`` 直接取消那次播放）。"""
        volc.plan = lambda text: Plan(first_delay=5.0) if "确认" in text else _plan(text)
        client = TtsClient(Credentials("a", "b", "c"))

        async def consume():
            async for _ in client.synthesize(REQUEST):
                pass

        task = asyncio.create_task(consume())
        await _until(lambda: volc.texts() == [REQUEST])
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.abandoned == 1

        first = await _first_byte(client, REPORT)
        assert first < 1.0
        assert volc.connections == 2
        await client.aclose()

    async def test_a_late_close_of_the_old_generator_does_not_touch_the_new_connection(
        self, volc
    ):
        """没人关的旧生成器（交给垃圾回收）晚到的收尾，不许误伤下一句已经换上的连接。"""
        client = TtsClient(Credentials("a", "b", "c"))
        old = client.synthesize(REQUEST)
        await old.__anext__()
        # 没关旧的就开下一句：开头就发现上一句没收完，先扔脏连接。
        first = await _first_byte(client, REPORT)
        assert first < 1.0
        assert client.abandoned == 1
        current = client._ws
        await old.aclose()  # 垃圾回收哪天才想起来关它
        assert client._ws is current, "旧生成器的收尾不能扔掉新连接"
        await _first_byte(client, REPORT)
        assert volc.connections == 2
        await client.aclose()

    async def test_usage_counts_the_abandoned_sentence_once(self, volc):
        """账本：被放弃的那句在把文本交给火山那一刻就记了（火山照样按提交的字数
        计费），下一句不再因为「读到残帧 → 重念」多记一遍。"""
        ledger = Ledger()
        client = TtsClient(Credentials("a", "b", "c"), usage=ledger)
        await _abandon_after(client, REQUEST)
        await _first_byte(client, REPORT)
        assert ledger.chars == [len(REQUEST), len(REPORT)]
        await client.aclose()

    async def test_dropping_a_dead_connection_never_waits_for_the_close_handshake(self):
        class HangingSocket:
            closed = False

            async def close(self):
                await asyncio.sleep(30)

        client = TtsClient(Credentials("a", "b", "c"))
        client._ws = HangingSocket()
        started = time.monotonic()
        await client._discard_connection()
        assert time.monotonic() - started < 0.1
        assert client._ws is None


class TestInCall:
    async def test_retracted_request_then_confirmation_cache_miss_then_report(
        self, volc, tmp_path
    ):
        """撤回一条正在合成的「要你批准」→ 确认句缓存没命中也照常合成 → 汇报首包正常。"""
        inner = TtsClient(Credentials("a", "b", "c"))
        tts = CachedTts(inner, tmp_path / "empty-cache", voice="v", speed_ratio=1.0)
        tl = Timeline()
        session = _plain_session(tl, tts)
        topic = ReportTopic("t1", "needs_confirm", "s1")
        report = asyncio.create_task(session.report(REQUEST, None, topic=topic))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        assert session.retract(task_id="t1", confirmation=DECISION_CONFIRM_ALLOW)
        await asyncio.wait_for(report, 3.0)

        assert inner.abandoned == 1
        assert ("say_start", DECISION_CONFIRM_ALLOW) in tl.items
        # 确认句没走缓存：在一条新连接上合成、完整念完
        assert volc.texts() == [REQUEST, DECISION_CONFIRM_ALLOW]
        assert [r.conn for r in volc.records if r.what == "task"] == [1, 2]

        started = time.monotonic()
        await asyncio.wait_for(session.report(REPORT, None), 3.0)
        assert time.monotonic() - started < 1.5
        assert volc.texts() == [REQUEST, DECISION_CONFIRM_ALLOW, REPORT]
        assert volc.connections == 2, "确认句那条连接念完是干净的，汇报接着用"
        await inner.aclose()

    async def test_talk_interrupt_mid_sentence_drops_the_connection_too(self, volc):
        inner = TtsClient(Credentials("a", "b", "c"))
        tl, agent = Timeline(), {"status": "idle"}
        session, conn = _call(tl, agent, tts=inner)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle()
        speaking = asyncio.create_task(session.say(REQUEST))
        await _until(lambda: tl.kinds().count("frame") >= 5)
        conn.push(TalkInterrupt())
        await asyncio.wait_for(speaking, 3.0)
        assert inner.abandoned == 1

        started = time.monotonic()
        first = await _first_byte(inner, REPORT)
        assert first < 1.0 and time.monotonic() - started < 1.0
        assert volc.texts() == [REQUEST, REPORT]
        conn.close()
        await run
        await inner.aclose()
