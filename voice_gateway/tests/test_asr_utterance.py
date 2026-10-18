# SPDX-License-Identifier: AGPL-3.0-only
"""一次「按住说话」= 一条 ASR 请求。

**这组测试守的是钱**。在此之前，`AsrSession` 跟着 WS 连接活一辈子，空闲期靠
`session.py` 的保活按 1:1 往里喂静音——App 只要连着，一个字不说也在烧火山的
音频时长。2026-09-17 把用户的**终身**配额烧光了：日志里「服务端已消化秒」
最大 45236 秒（12.6 小时），而真实说话累计只有百来秒；用户一度同时挂着两条
连接，就是两份时长在烧。

新的形状：按下才开请求，松手就收，空闲时**根本没有会话**。于是
45000081（久不送包被判会话结束）那个老 bug 也从根上没了——不存在的会话
不会超时。
"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway import asr as asr_mod
from voice_gateway.asr import UPLINK_CHUNK_MS, AsrSession
from voice_gateway.constants import SAMPLE_RATE, SAMPLE_WIDTH
from voice_gateway.volc_protocol import Credentials, MessageType, parse

CHUNK = SAMPLE_RATE * SAMPLE_WIDTH * UPLINK_CHUNK_MS // 1000


class FakeSocket:
    """假的上行连接。

    收到带结束标志的那一包就结束迭代——真实服务正是这样：把最终结果发完
    就关连接，所以 `end_utterance()` 等的是「读循环自己结束」。
    """

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._queue: asyncio.Queue = asyncio.Queue()

    async def send(self, raw: bytes) -> None:
        self.sent.append(raw)
        if parse(raw).is_last:
            self._queue.put_nowait(None)

    async def close(self) -> None:
        self.closed = True
        self._queue.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        return item

    @property
    def audio(self) -> list[bytes]:
        return [
            m.payload
            for m in (parse(raw) for raw in self.sent)
            if m.type == MessageType.AUDIO_ONLY_REQUEST
        ]

    @property
    def last_is_final(self) -> bool:
        return bool(self.sent) and parse(self.sent[-1]).is_last


@pytest.fixture
def sockets(monkeypatch):
    """把 websockets.connect 换掉，记下开过几条连接。"""
    made: list[FakeSocket] = []

    async def fake_connect(url, additional_headers=None, max_size=None, **_kw):
        socket = FakeSocket()
        made.append(socket)
        return socket

    monkeypatch.setattr(asr_mod.websockets, "connect", fake_connect)
    return made


def _app_session(**kw) -> AsrSession:
    """App / WS 路径的那套参数。"""
    return AsrSession(
        Credentials("app", "token", "res"),
        connect_on_enter=False,
        pad_uplink=False,
        **kw,
    )


class TestIdleCostsNothing:
    """空闲时不该有任何东西在烧时长。"""

    async def test_entering_opens_no_request_on_the_app_path(self, sockets):
        async with _app_session():
            pass
        assert sockets == [], "App 只是连上来，还没说话，不该开 ASR 请求"

    async def test_the_phone_path_still_connects_on_entry(self, sockets):
        """电话路径不能被顺手改掉：接通那一刻音频就开始流，会话本来就该在。"""
        async with AsrSession(Credentials("a", "b", "c")):
            pass
        assert len(sockets) == 1

    async def test_an_idle_app_session_sends_nothing_at_all(self, sockets):
        """这条就是 45236 秒那件事的墓志铭。"""
        session = _app_session()
        await asyncio.sleep(0.05)
        assert sockets == []
        await session.aclose()


class TestPressAndRelease:
    async def test_pressing_opens_exactly_one_request(self, sockets):
        session = _app_session()
        await session.begin_utterance()
        assert len(sockets) == 1
        await session.aclose()

    async def test_pressing_again_while_open_does_not_stack_requests(self, sockets):
        """连着按两下不该开出两条来，那会把序列号和去重键搅在一起。"""
        session = _app_session()
        await session.begin_utterance()
        await session.begin_utterance()
        assert len(sockets) == 1
        await session.aclose()

    async def test_releasing_sends_a_final_packet(self, sockets):
        """松手发的是带负序列号的结束包——服务端收到就立刻吐最后一句定稿，
        不用再等 end_window 那 800ms 静音。"""
        session = _app_session()
        await session.begin_utterance()
        await session.feed(b"\x07" * CHUNK * 2)
        await session.end_utterance()

        assert sockets[0].last_is_final

    async def test_releasing_closes_the_request(self, sockets):
        session = _app_session()
        await session.begin_utterance()
        await session.end_utterance()
        assert sockets[0].closed
        assert session._ws is None

    async def test_releasing_does_not_end_the_result_stream(self, sockets):
        """和 finish() 的区别就在这儿：这句说完了，但人还要接着说下一句。

        往结果队列里放 None 会把消费者收掉，那之后用户说什么都没人听。
        """
        session = _app_session()
        await session.begin_utterance()
        await session.end_utterance()

        assert session._finished is False
        assert session._results.empty()

    async def test_the_next_press_opens_a_fresh_request(self, sockets):
        session = _app_session()
        await session.begin_utterance()
        await session.end_utterance()
        await session.begin_utterance()

        assert len(sockets) == 2
        await session.aclose()

    async def test_pressing_repeatedly_never_burns_the_reconnect_budget(self, sockets):
        """按下开请求是**我们主动开的**，不是在修一条断掉的连接。

        算进 MAX_RECONNECTS 的话，按十次说话按钮就把重连额度用光了，
        之后真断线反而修不回来。
        """
        session = _app_session()
        for _ in range(12):
            await session.begin_utterance()
            await session.end_utterance()

        assert len(sockets) == 12
        assert session._reconnects == 0
        assert session._finished is False

    async def test_a_fresh_request_restarts_the_audio_timeline(self, sockets):
        """每条请求的音频时间轴都从 0 开始。

        去重键留着会误伤新句子（新句子的 start/end 也从 0 数），序列号不重置
        服务端会按错误的偏移解析。漏掉任何一样，下一句话都会错得很安静。
        """
        session = _app_session()
        await session.begin_utterance()
        await session.feed(b"\x07" * CHUNK * 2)
        session._emitted.add((0, 1000))
        await session.end_utterance()
        await session.begin_utterance()

        assert session._emitted == set()
        assert session._first_audio_at is None
        assert session._sent_ms == 0
        await session.aclose()


class TestNoPaddingOnTheAppPath:
    """`_catch_up` 是第二个静音来源，也得堵上。

    它的病历说的是**老 SIP 链路**：手机侧静音抑制不发 RTP，服务端时间轴落后。
    App 这条路不是这个形状——麦克风 tap 只要按着就一直出样本，20ms 一帧原样
    送，没有谁会把静音省掉。在那条路上补齐纯属浪费，而每一毫秒都是钱。
    """

    async def test_the_app_path_never_pads_silence(self):
        session = _app_session()
        session._ws = FakeSocket()
        session._first_audio_at = asyncio.get_event_loop().time() - 5.0
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)

        assert all(set(p) != {0} for p in session._ws.audio), "App 路径不该补静音"

    async def test_the_phone_path_still_pads(self):
        """SIP 链路还是活的生产服务，不能顺手把它的补齐拆掉。"""
        import time

        session = AsrSession(Credentials("a", "b", "c"))
        session._ws = FakeSocket()
        session._first_audio_at = time.monotonic() - 2.0
        await session.feed(b"\x01" * CHUNK)
        await session.feed(b"\x01" * CHUNK)

        assert any(set(p) == {0} for p in session._ws.audio), "电话路径的补齐没了"


class TestDailyCap:
    """花费上限（2026-09-28）：超了就不开新的请求，并且给用户一句人话。"""

    async def test_sent_audio_is_counted(self, sockets):
        from voice_gateway.usage import UsageLedger

        ledger = UsageLedger(None, owner="t")
        session = _app_session(usage=ledger)
        await session.begin_utterance()
        await session.feed(b"\x07" * CHUNK * 3)
        await session.end_utterance()
        # 三片：两片随 feed 发出，最后一片随结束包发出
        assert ledger.totals()[0] == pytest.approx(0.3)
        await session.aclose()

    async def test_over_cap_opens_nothing_and_says_why(self, sockets):
        from voice_gateway.usage import ASR_CAP_MESSAGE, UsageLedger

        ledger = UsageLedger(None, owner="t", asr_cap_seconds=10)
        ledger.add_asr_seconds(10)
        told: list[str] = []

        async def notice(message):
            told.append(message)

        session = _app_session(usage=ledger, on_budget=notice)
        await session.begin_utterance()
        await session.feed(b"\x07" * CHUNK * 5)
        await session.end_utterance()
        assert sockets == [], "超了上限，feed 也不许偷偷把请求补开出来"
        assert told == [ASR_CAP_MESSAGE]
        assert ledger.totals()[0] == 10
        await session.aclose()


def _server_response(utterances: list[dict]) -> bytes:
    """FULL_SERVER_RESPONSE：头 + 序列号 + 长度 + JSON（不压缩）。"""
    import json
    import struct

    body = json.dumps({"result": {"text": "", "utterances": utterances}}).encode()
    return (
        bytes([0x11, (MessageType.FULL_SERVER_RESPONSE << 4) | 0x01, 0x10, 0x00])
        + struct.pack(">i", 1)
        + struct.pack(">I", len(body))
        + body
    )


class TestAbortUtterance:
    """挂断时这句没说完（2026-10-01）：不发结束包、直接关掉，账照实记。"""

    async def test_abort_sends_no_final_packet_and_drops_the_unsent_tail(self, sockets):
        from voice_gateway.usage import UsageLedger

        ledger = UsageLedger(None, owner="t")
        session = _app_session(usage=ledger)
        await session.begin_utterance()
        await session.feed(b"\x07" * CHUNK * 3)  # 两片发出，第三片压着
        await session.abort_utterance()

        socket = sockets[0]
        assert socket.closed, "这条请求关掉了"
        assert not socket.last_is_final, "不发结束包：不要服务端把半句定稿吐回来"
        assert len(socket.audio) == 2, "压着的那片不再送"
        assert ledger.totals()[0] == pytest.approx(0.2), "账只记真送出去的两片"
        await session.aclose()

    async def test_abort_right_after_opening_sends_no_empty_packet(self, sockets):
        """门刚开、一片音频都还没发出去就挂了：不发空的结束包（那会换回 fail to resample）。"""
        session = _app_session()
        await session.begin_utterance()
        await session.feed(b"\x07" * (CHUNK // 2))
        await session.abort_utterance()
        assert sockets[0].audio == [], "一个音频包都没发"
        await session.aclose()

    async def test_next_utterance_opens_a_fresh_request_with_a_new_number(self, sockets):
        session = _app_session()
        await session.begin_utterance()
        assert session.request_no == 1
        await session.feed(b"\x07" * CHUNK * 3)
        await session.abort_utterance()
        await session.begin_utterance()
        assert session.request_no == 2
        assert len(sockets) == 2
        await session.feed(b"\x08" * CHUNK * 2)
        await session.end_utterance()
        assert {bytes(p[:1]) for p in sockets[1].audio} == {b"\x08"}, "上一句的尾巴没混进来"
        assert sockets[1].last_is_final
        await session.aclose()

    async def test_results_carry_their_request_number(self, sockets):
        session = _app_session()
        await session.begin_utterance()
        sockets[0]._queue.put_nowait(
            _server_response([{"text": "删掉这个", "definite": True, "start_time": 0, "end_time": 900}])
        )
        stream = session.results()
        got = await asyncio.wait_for(stream.__anext__(), 1.0)
        assert got.text == "删掉这个" and got.request == 1
        await session.aclose()
