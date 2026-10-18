# SPDX-License-Identifier: AGPL-3.0-only
"""ASR 请求开得慢（2026-10-03 第二轮）：退出会话再进来，第一句被吞。

真机（网关 UTC 02:59 / 03:03）：退出会话页、再进来重拨，第一句的 ASR 请求开了 4~5 秒
（火山那头慢在 TLS 握手）。以前读音频的循环全程卡在 ``begin_utterance`` 上：开好之后积压
的几秒音频一口气过门、门当场因「停顿够久」关上、紧接着发结束包；那会儿链路正慢，2 秒里
服务端一个中间结果都没回，我们就把连接拆了——整句白说，收尾还被关连接拖了 10 秒，下一句
的请求跟着排了 8 秒。

规则：

- 开请求放到后台，读循环一刻不等：帧照常过 VAD、过门；要送 ASR 的先按顺序攒着，开好
  后原样补送，补完才改直送。请求号当场要下来。
- 收尾（结束包）一定在这条请求的全部音频之后；下一条请求一定在上一条收完之后才开。
- 挂断时没说完、请求还没开好：攒着的不送，请求号记进丢弃名单。
- 松手兜底到点时请求还在收尾：等它收完再下「没听到内容」的结论。
"""

from __future__ import annotations

import asyncio

from structlog.testing import capture_logs
from test_call_word_loss import NOISE, _frames, voice
from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _session
from test_session_call import _call_session, _settle

from voice_gateway.asr import Transcript
from voice_gateway.transport import AudioIn, CallEnd, CallStart, TalkEnd, TalkStart


class SlowOpenAsr(ScriptedAsr):
    """开请求要等测试放行（模拟火山 3~8 秒建连）；按先后记下每个动作。"""

    def __init__(self) -> None:
        super().__init__()
        self.journal: list[tuple] = []
        self.gate = asyncio.Event()
        self.by_request: dict[int, bytearray] = {}
        self.end_delay = 0.0
        self.on_end = None

    async def begin_utterance(self, request: int | None = None) -> None:
        self.journal.append(("begin-start", request))
        await self.gate.wait()
        await super().begin_utterance(request)
        self.journal.append(("begin-done", self.request_no))

    async def feed(self, pcm: bytes) -> None:
        await super().feed(pcm)
        self.journal.append(("feed", self.request_no))
        self.by_request.setdefault(self.request_no, bytearray()).extend(pcm)

    async def end_utterance(self) -> None:
        if self.on_end is not None:
            self.on_end(self.request_no)
        if self.end_delay:
            await asyncio.sleep(self.end_delay)
        await super().end_utterance()
        self.journal.append(("end", self.request_no))


def _order_ok(journal, request):
    """这条请求：开好 → 送音频 → 收尾，没有一帧落在收尾之后。"""
    mine = [kind for kind, n in journal if n == request and kind != "begin-start"]
    assert mine[0] == "begin-done", mine
    assert mine[-1] == "end", mine
    assert "end" not in mine[:-1]


class TestCallKeepsReadingWhileOpening:
    async def test_whole_first_sentence_goes_in_even_if_the_request_opens_after_it_ended(self):
        """请求开好之前整句都说完了、门也关了：整句一帧不少补进去，结束包在最后。"""
        asr, conn = SlowOpenAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr, call_hangover_ms=800, call_preroll_ms=1000)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        with capture_logs() as logs:
            for i in range(60):
                conn.push(AudioIn(voice(i)))
            for _ in range(45):
                conn.push(AudioIn(NOISE))
            await _settle(600)
            events = [e["event"] for e in logs]
            # 读循环没被卡住：请求还没开好，门已经按帧数正常关上了。
            assert "停顿够久了，收掉这条识别请求" in events
            assert "识别请求开好了" not in events
            assert asr.fed == [], "请求没开好之前一帧都不该送"
            asr.gate.set()
            await _settle(600)
        opened = next(e for e in logs if e["event"] == "识别请求开好了")
        assert opened["请求号"] == 1 and opened["句号"] == 1
        assert opened["积压待补送秒"] > 1.0
        frames = _frames(bytes(asr.by_request[1]))
        assert [f for f in frames if f[:1] == b"\x01"] == [voice(i) for i in range(60)]
        _order_ok(asr.journal, 1)
        closed = next(e for e in logs if e["event"] == "这一句收尾")
        assert closed["请求号"] == 1
        conn.close()
        await run

    async def test_second_sentence_waits_for_the_first_to_close_but_reading_does_not(self):
        asr, conn = SlowOpenAsr(), ScriptedTransport()
        asr.gate.set()
        asr.end_delay = 0.2  # 第一条收尾慢（等定稿）
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        for i in range(10):
            conn.push(AudioIn(voice(1)))
        for _ in range(8):
            conn.push(AudioIn(NOISE))  # 门关
        await _settle(200)
        for _ in range(10):
            conn.push(AudioIn(voice(2)))  # 第一条还在收尾，又开口
        for _ in range(8):
            conn.push(AudioIn(NOISE))
        await _settle(200)
        assert asr.utterances == 1, "第一条没收完，第二条不许开"
        await asyncio.sleep(0.6)
        assert asr.utterances == 2
        _order_ok(asr.journal, 1)
        _order_ok(asr.journal, 2)
        first_end = asr.journal.index(("end", 1))
        second_begin = asr.journal.index(("begin-done", 2))
        assert first_end < second_begin
        assert voice(2) in _frames(bytes(asr.by_request[2]))
        conn.close()
        await run

    async def test_exit_and_reenter_then_slow_first_sentence_is_complete(self):
        """退出会话（挂断）→ 再进来重拨 → 第一句请求开得慢：整句照样进 ASR、定稿照样派。"""
        asr, conn, tts = SlowOpenAsr(), ScriptedTransport(), FakeTts()
        asr.gate.set()
        session = _call_session(conn, asr=asr, tts=tts, call_hangover_ms=800, call_preroll_ms=1000)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        conn.push(CallEnd())
        await _settle(100)
        asr.gate.clear()  # 再进来这一通，第一条请求开得慢
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        for i in range(40):
            conn.push(AudioIn(voice(i)))
        for _ in range(45):
            conn.push(AudioIn(NOISE))
        await _settle(400)
        asr.gate.set()
        await _settle(400)
        assert [f for f in _frames(bytes(asr.by_request[1])) if f[:1] == b"\x01"] == [
            voice(i) for i in range(40)
        ]
        asr.push(Transcript(text="删除这个新建的文件。", definite=True, request=1))
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：删除这个新建的文件。"]
        conn.close()
        await run

    async def test_hangup_while_opening_drops_the_half_sentence_without_sending_it(self):
        asr, conn = SlowOpenAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        for _ in range(10):
            conn.push(AudioIn(voice(3)))  # 门开着、请求还在开
        await _settle(200)
        with capture_logs() as logs:
            conn.push(CallEnd())
            await _settle(100)
            asr.gate.set()
            await _settle(200)
        assert asr.fed == [], "没说完的半句：攒着的不送（不花钱）"
        assert 1 in session._dropped_requests
        assert "识别请求开好了" not in [e["event"] for e in logs]
        conn.close()
        await run


class TestPushToTalkReleasedBeforeOpen:
    async def test_release_before_the_request_opens_still_sends_everything_then_ends(self):
        asr, conn, tts = SlowOpenAsr(), ScriptedTransport(), FakeTts()
        session = _session(conn, asr=asr, tts=tts, vad=None, greeting="", ptt_endpoint_seconds=0.01)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        for i in range(30):
            conn.push(AudioIn(voice(i)))
        conn.push(TalkEnd())
        await _settle(200)
        assert asr.fed == []
        asr.gate.set()
        await _settle(200)
        assert _frames(bytes(asr.by_request[1])) == [voice(i) for i in range(30)]
        _order_ok(asr.journal, 1)
        conn.close()
        await run

    async def test_flush_waits_for_a_slow_close_instead_of_giving_up(self):
        """松手兜底（0.01 + 0.8 秒）到点时请求还在收尾：等它，定稿到了照常派。"""
        asr, conn, tts = SlowOpenAsr(), ScriptedTransport(), FakeTts()
        asr.gate.set()
        asr.end_delay = 1.3

        def late_final(request):
            async def push():
                await asyncio.sleep(1.1)
                asr.push(Transcript(text="看下磁盘", definite=True, request=request))

            asyncio.get_running_loop().create_task(push())

        asr.on_end = late_final
        session = _session(conn, asr=asr, tts=tts, vad=None, greeting="", ptt_endpoint_seconds=0.01)
        run = asyncio.create_task(session.run())
        with capture_logs() as logs:
            conn.push(TalkStart())
            conn.push(AudioIn(voice(1)))
            conn.push(TalkEnd())
            await asyncio.sleep(1.5)
        events = [e["event"] for e in logs]
        assert "松手后没听到内容" not in events
        assert "松手后定稿还在路上，等这条请求收完" in events
        assert tts.spoken == ["我听到你说：看下磁盘"]
        conn.close()
        await run


class WarmAsr(SlowOpenAsr):
    def __init__(self) -> None:
        super().__init__()
        self.gate.set()
        self.warmed: list[str] = []
        self.keep_warm = False

    def prewarm(self, reason: str) -> None:
        self.warmed.append(reason)


class TestPrewarm:
    async def test_call_keeps_a_spare_warm_and_rewarms_after_each_sentence(self):
        asr, conn = WarmAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle(50)
        assert asr.warmed == ["通话开始"] and asr.keep_warm is True
        for _ in range(10):
            conn.push(AudioIn(voice(1)))
        for _ in range(8):
            conn.push(AudioIn(NOISE))
        await _settle(300)
        assert asr.warmed[-1] == "一句刚收尾"
        conn.push(CallEnd())
        await _settle(50)
        assert asr.keep_warm is False, "挂了就不再自己续备用连接"
        conn.close()
        await run
