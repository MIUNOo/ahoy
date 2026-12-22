# SPDX-License-Identifier: AGPL-3.0-only
"""持续通话吞字（2026-10-03）：一句话的前半段 / 开头几个字没进识别。

真机（网关 UTC 16:17~16:19）：「在 test 四文件里加一行，叫你好」被劈成三条识别请求，
第一条认成「泰式按摩」、最后一条的结果没回来；「删除刚刚增加的那一行」只认出后半句；
「删除这个 test 文件以及 hello world 文件」只认出「以及 hello world 文件」。按住说话 /
按住打断（不过门）从没丢过。

规则：

- 门关着时滚动预录 1 秒（不送 ASR、不花钱）；agent 说话 / 回声保护期的帧不进预录。
  VAD 晚认出人声时，开头靠它补回来。
- 一句话中间夹一小段全 0（兜底采集的毛病）= 静音：照常数停顿，不重置 VAD、不重开。
- 「等尾巴定稿时又开口」续上同一句：前面已经送过 ASR 的音频整段补进新请求，旧请求的
  结果不用（新请求一个字都没回来时退回用它们，且不派两遍）。
- VAD 只在「采集真的断了很久（≥1.5 秒全 0）之后恢复」时重置，一句话进行中不重置。
- 挂断丢半句（2b1401c）不受影响：续上的整句一起丢。
"""

from __future__ import annotations

import asyncio

from structlog.testing import capture_logs
from test_session import FakeTts, ScriptedAsr, ScriptedTransport
from test_session_call import QUIET, FakeCallVad, SlowTts, _call_session, _settle

from voice_gateway.asr import Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.gate import CLOSE_HANGOVER, CLOSE_MUTED, GateAction, SpeechGate
from voice_gateway.session import CAPTURE_GAP_RESET_FRAMES
from voice_gateway.transport import AudioIn, CallEnd, CallStart, TalkEnd, TalkInterrupt

# FakeCallVad 只认第一个字节 1 为人声；其余字节用来认出「是哪一段」。
def voice(tag: int) -> bytes:
    return b"\x01" + bytes([tag]) * (BYTES_PER_FRAME - 1)


# 不是全 0、VAD 也不认的帧：用户已经在说、VAD 还没认出来的那几个字（或者底噪）。
def soft(tag: int) -> bytes:
    return b"\x02" + bytes([tag]) * (BYTES_PER_FRAME - 1)


NOISE = b"\x05" * BYTES_PER_FRAME


def _frames(fed: bytes) -> list[bytes]:
    return [fed[i : i + BYTES_PER_FRAME] for i in range(0, len(fed), BYTES_PER_FRAME)]


class RequestAsr(ScriptedAsr):
    """按请求号记下每条请求收到的音频（假火山 ASR）。"""

    def __init__(self) -> None:
        super().__init__()
        self.by_request: dict[int, bytearray] = {}

    async def feed(self, pcm: bytes) -> None:
        await super().feed(pcm)
        self.by_request.setdefault(self.request_no, bytearray()).extend(pcm)


def _wordloss_session(conn, asr, *, tts=None, **kw):
    kw.setdefault("call_hangover_ms", 800)  # 40 帧（这些用例按 40 帧数；线上 2026-12-22 起是 1500）
    kw.setdefault("call_preroll_ms", 1000)  # 50 帧，和线上一样
    return _call_session(conn, asr=asr, tts=tts, **kw)


class TestGateDefaults:
    def test_preroll_is_one_second_by_default(self):
        gate = SpeechGate()
        for i in range(80):
            gate.feed(soft(i), voiced=False, muted=False)
        steps = gate.feed(voice(200), voiced=True, muted=False)
        head = steps[1].pcm
        assert len(head) == 51 * BYTES_PER_FRAME, "1 秒预录（50 帧）+ 当前帧"
        assert _frames(head)[0] == soft(30), "最早的那 30 帧滚出去了"

    def test_close_says_why(self):
        gate = SpeechGate(preroll_ms=0, hangover_ms=40)
        gate.feed(voice(1), voiced=True, muted=False)
        gate.feed(NOISE, voiced=False, muted=False)
        steps = gate.feed(NOISE, voiced=False, muted=False)
        assert steps[-1].action is GateAction.CLOSE and steps[-1].reason == CLOSE_HANGOVER
        gate.feed(voice(1), voiced=True, muted=False)
        steps = gate.feed(voice(1), voiced=True, muted=True)
        assert steps == [steps[0]] and steps[0].reason == CLOSE_MUTED


class TestZerosInTheMiddle:
    async def test_a_short_zero_burst_mid_sentence_keeps_one_request_and_all_audio(self):
        """人声 → 0.4 秒全 0 → 人声：一条请求、整句（含那段全 0）都进 ASR，VAD 不重置。"""
        asr, conn = RequestAsr(), ScriptedTransport()
        session = _wordloss_session(conn, asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        with capture_logs() as logs:
            for _ in range(30):
                conn.push(AudioIn(voice(10)))
            for _ in range(20):
                conn.push(AudioIn(QUIET))
            for _ in range(30):
                conn.push(AudioIn(voice(20)))
            for _ in range(45):
                conn.push(AudioIn(NOISE))
            await _settle(600)
        assert asr.utterances == 1, "中间那 0.4 秒全 0 不该把一句话劈成两条请求"
        frames = _frames(bytes(asr.by_request[1]))
        assert frames.count(voice(10)) == 30 and frames.count(voice(20)) == 30
        assert frames.count(QUIET) == 20
        assert session._call_vad.resets == 0
        events = [e["event"] for e in logs]
        assert "上行开始全 0（数字静音）" in events
        assert "上行全 0 结束，真声音回来了" in events
        assert "VAD 重置" not in events
        zero_end = next(e for e in logs if e["event"] == "上行全 0 结束，真声音回来了")
        assert zero_end["持续秒"] == 0.4 and zero_end["句号"] == 1
        conn.close()
        await run


class TestLateVad:
    async def test_late_recognition_is_covered_by_the_one_second_preroll(self):
        """VAD 晚认出 0.6 秒：开头那 30 帧靠预录补进同一条请求。"""
        asr, conn = RequestAsr(), ScriptedTransport()
        session = _wordloss_session(conn, asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(40):
            conn.push(AudioIn(NOISE))
        for i in range(30):
            conn.push(AudioIn(soft(100 + i)))
        for _ in range(20):
            conn.push(AudioIn(voice(1)))
        for _ in range(45):
            conn.push(AudioIn(NOISE))
        await _settle(600)
        assert asr.utterances == 1
        frames = _frames(bytes(asr.by_request[1]))
        assert frames[:20] == [NOISE] * 20, "预录 1 秒 = 20 帧底噪 + 30 帧没认出的开头"
        assert frames[20:50] == [soft(100 + i) for i in range(30)]
        assert frames[50] == voice(1)
        conn.close()
        await run


class TestReopenKeepsTheFirstHalf:
    async def _speak_split_sentence(self, conn):
        for _ in range(10):
            conn.push(AudioIn(NOISE))
        for _ in range(25):
            conn.push(AudioIn(voice(10)))  # 前半句
        for _ in range(42):
            conn.push(AudioIn(NOISE))  # 停顿够久（> 800ms）：门关了
        for _ in range(25):
            conn.push(AudioIn(voice(20)))  # 等尾巴定稿时又开口：后半句
        for _ in range(42):
            conn.push(AudioIn(NOISE))

    async def test_continuation_carries_the_first_half_into_the_new_request(self):
        asr, conn, tts = RequestAsr(), ScriptedTransport(), FakeTts()
        session = _wordloss_session(conn, asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        with capture_logs() as logs:
            await self._speak_split_sentence(conn)
            await _settle(800)
            assert asr.utterances == 2
            first = _frames(bytes(asr.by_request[1]))
            second = _frames(bytes(asr.by_request[2]))
            assert second[: len(first)] == first, "第二条请求开头就是第一条送过的全部音频"
            assert second.count(voice(10)) == 25 and second.count(voice(20)) == 25
            # 第一条请求的定稿（只有前半句、认错了）来得晚：不用。
            asr.push(Transcript(text="泰式按摩。", definite=True, request=1))
            await _settle(30)
            asr.push(Transcript(text="在 test 四文件里加一行，叫你好。", definite=True, request=2))
            await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：在 test 四文件里加一行，叫你好。"]
        opened = [e for e in logs if e["event"] == "听到人声，开一条识别请求"]
        assert [e["续上一句"] for e in opened] == [False, True]
        carried = next(e for e in logs if e["event"] == "续上一句：前面的音频整段补进新请求，旧请求的结果不用")
        assert carried["被替换的请求号"] == [1]
        closed = [e for e in logs if e["event"] == "这一句收尾"]
        assert [e.get("请求号") for e in closed] == [1, 2]
        assert closed[1]["补进前文秒"] == round(len(asr.by_request[1]) / 16000, 2)
        conn.close()
        await run

    async def test_first_half_text_that_already_arrived_is_replaced_not_doubled(self):
        """第一条的定稿在第二条开门之前就到了、攒着：续上之后它被替换，不跟新的拼两遍。"""
        asr, conn, tts = RequestAsr(), ScriptedTransport(), FakeTts()
        session = _wordloss_session(conn, asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(25):
            conn.push(AudioIn(voice(10)))
        for _ in range(30):
            conn.push(AudioIn(NOISE))  # 还没停顿够：门开着，定稿先攒着
        await _settle(300)
        asr.push(Transcript(text="泰式按摩。", definite=True, request=1))
        await _settle(30)
        for _ in range(12):
            conn.push(AudioIn(NOISE))  # 停顿够了：关门
        for _ in range(25):
            conn.push(AudioIn(voice(20)))  # 等尾巴时又开口
        for _ in range(42):
            conn.push(AudioIn(NOISE))
        await _settle(800)
        asr.push(Transcript(text="在 test 四文件里加一行，叫你好。", definite=True, request=2))
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：在 test 四文件里加一行，叫你好。"]
        conn.close()
        await run

    async def test_falls_back_to_the_old_text_once_if_the_new_request_returns_nothing(self):
        asr, conn, tts = RequestAsr(), ScriptedTransport(), FakeTts()
        session = _wordloss_session(conn, asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await self._speak_split_sentence(conn)
        await _settle(800)
        asr.push(Transcript(text="前半句。", definite=True, request=1))
        await asyncio.sleep(1.0)  # 等过松手兜底（0.01 + 0.8 秒），新请求一个字都没回来
        assert tts.spoken == ["我听到你说：前半句。"]
        asr.push(Transcript(text="整句。", definite=True, request=2))  # 晚到的：不再派一遍
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：前半句。"]
        conn.close()
        await run

    async def test_a_new_sentence_after_dispatch_carries_nothing(self):
        asr, conn, tts = RequestAsr(), ScriptedTransport(), FakeTts()
        session = _wordloss_session(conn, asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(25):
            conn.push(AudioIn(voice(10)))
        for _ in range(42):
            conn.push(AudioIn(NOISE))
        await _settle(400)
        asr.push(Transcript(text="第一句。", definite=True, request=1))
        await asyncio.sleep(0.05)
        for _ in range(25):
            conn.push(AudioIn(voice(20)))
        for _ in range(42):
            conn.push(AudioIn(NOISE))
        await _settle(600)
        assert asr.utterances == 2
        assert voice(10) not in _frames(bytes(asr.by_request[2])), "上一句已经派了，不补"
        conn.close()
        await run

    async def test_hanging_up_mid_continuation_drops_the_whole_sentence(self):
        """挂断丢半句（2b1401c）：续上的那条还开着就挂 → 两条请求都作废，什么都不派。"""
        asr, conn, tts = RequestAsr(), ScriptedTransport(), FakeTts()
        session = _wordloss_session(conn, asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(25):
            conn.push(AudioIn(voice(10)))
        for _ in range(42):
            conn.push(AudioIn(NOISE))
        for _ in range(10):
            conn.push(AudioIn(voice(20)))  # 续上、还没说完
        await _settle(500)
        assert asr.utterance_open
        conn.push(CallEnd())
        await _settle(100)
        assert asr.aborted == [2]
        asr.push(Transcript(text="删掉这个。", definite=True, request=1))
        asr.push(Transcript(text="删掉这个文件。", definite=True, request=2))
        await asyncio.sleep(1.0)
        assert tts.spoken == []
        conn.close()
        await run


class TestPrerollExcludesAgentSpeech:
    async def test_frames_while_agent_speaks_never_reach_the_preroll(self):
        asr, conn = RequestAsr(), ScriptedTransport()
        tts = SlowTts(frames=60)
        session = _wordloss_session(conn, asr, tts=tts)
        session.player._frame_ms = 5
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=True))
        await asyncio.sleep(0.02)
        for _ in range(30):
            conn.push(AudioIn(soft(77)))  # 念的时候录到的回声
        await asyncio.sleep(0.6)
        assert not session._agent_speaking()
        for _ in range(5):
            conn.push(AudioIn(NOISE))
        for _ in range(10):
            conn.push(AudioIn(voice(1)))
        for _ in range(45):
            conn.push(AudioIn(NOISE))
        await _settle(500)
        assert asr.utterances == 1
        frames = _frames(bytes(asr.by_request[1]))
        assert soft(77) not in frames, "agent 说话期间的帧不进预录"
        assert frames[:5] == [NOISE] * 5 and frames[5] == voice(1)
        conn.close()
        await run


class TestVadResetOnlyAfterALongGap:
    async def test_long_gap_while_closed_resets_the_vad(self):
        asr, conn = RequestAsr(), ScriptedTransport()
        session = _wordloss_session(conn, asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        with capture_logs() as logs:
            for _ in range(CAPTURE_GAP_RESET_FRAMES - 1):
                conn.push(AudioIn(QUIET))
            conn.push(AudioIn(NOISE))  # 1.48 秒：还不算采集断了
            await _settle(300)
            assert session._call_vad.resets == 0
            for _ in range(CAPTURE_GAP_RESET_FRAMES):
                conn.push(AudioIn(QUIET))
            conn.push(AudioIn(NOISE))
            await _settle(300)
        assert session._call_vad.resets == 1
        reset = next(e for e in logs if e["event"] == "VAD 重置")
        assert "采集断了 1.5 秒" in reset["原因"]
        conn.close()
        await run

    async def test_long_gap_while_holding_talk_interrupt_does_not_reset(self):
        asr, conn = RequestAsr(), ScriptedTransport()
        session = _wordloss_session(conn, asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(TalkInterrupt())
        with capture_logs() as logs:
            for _ in range(10):
                conn.push(AudioIn(voice(1)))
            for _ in range(CAPTURE_GAP_RESET_FRAMES + 5):
                conn.push(AudioIn(QUIET))
            for _ in range(10):
                conn.push(AudioIn(voice(2)))
            await _settle(500)
        assert session._call_vad.resets == 0
        assert any(e["event"] == "VAD 不重置：一句话正在进行" for e in logs)
        conn.push(TalkEnd())
        await _settle(100)
        conn.close()
        await run
