# SPDX-License-Identifier: AGPL-3.0-only
"""会话编排测试：听到什么、回什么、什么时候闭嘴。

用假的 ASR / TTS / VAD 驱动，不碰网络也不碰 Asterisk。重点是三件事的时序：
问候语、定稿文本触发回复、以及用户插话时立刻停止播放。
"""

from __future__ import annotations

import asyncio
import wave

import pytest
from structlog.testing import capture_logs

from voice_gateway.asr import Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.registry import CallContext
from voice_gateway.session import CallSession, echo_responder
from voice_gateway.transport import AudioIn, DtmfIn, TalkEnd, TalkStart, TransportEvent
from voice_gateway.vad import VadEvent, VadResult


class FakeTransport:
    def __init__(self, incoming: list[TransportEvent] | None = None) -> None:
        self._incoming = incoming or []
        self.sent: list[bytes] = []
        self.hung_up = False

    async def events(self):
        for event in self._incoming:
            yield event
            await asyncio.sleep(0)

    async def send_frame(self, pcm_frame: bytes) -> None:
        self.sent.append(pcm_frame)

    async def hangup(self) -> None:
        self.hung_up = True

    @property
    def sent_pcm(self) -> bytes:
        return b"".join(self.sent)


class FakeAsr:
    def __init__(self, transcripts: list[Transcript] | None = None) -> None:
        self._transcripts = transcripts or []
        self.fed: list[bytes] = []
        self.finished = False
        # 「按下才开 ASR 请求」之后，一次按住说话 = 一条请求。这两个计数让
        # 测试能直接问「此刻有没有请求开着」——空闲时必须是没有，那正是
        # 2026-09-17 烧光配额那件事的判据。
        self.utterances = 0
        self.utterance_open = False
        # 第几条请求（和 AsrSession.request_no 一样，开一条加一）；被取消的有哪几条。
        self.request_no = 0
        self.aborted: list[int] = []
        self.ended: list[int] = []

    def reserve_request(self) -> int:
        """和 AsrSession 一样：请求号先要下来，请求在后台开（2026-10-03 第二轮）。"""
        self._reserved = max(getattr(self, "_reserved", 0), self.request_no) + 1
        return self._reserved

    async def begin_utterance(self, request: int | None = None) -> None:
        self.utterances += 1
        self.request_no = request if request is not None else self.reserve_request()
        self.utterance_open = True

    async def end_utterance(self) -> None:
        self.utterance_open = False
        self.ended.append(self.request_no)

    async def abort_utterance(self) -> None:
        """挂断时没说完：不发结束包，直接关掉这条请求（2026-10-01）。"""
        self.utterance_open = False
        self.aborted.append(self.request_no)

    async def feed(self, pcm: bytes) -> None:
        self.fed.append(pcm)

    async def finish(self) -> None:
        self.finished = True

    async def results(self):
        for transcript in self._transcripts:
            yield transcript
            await asyncio.sleep(0)


class ScriptedTransport(FakeTransport):
    """事件由测试逐个推入，用来精确控制按钮与 ASR 定稿的先后。"""

    def __init__(self) -> None:
        super().__init__()
        self._queue: asyncio.Queue = asyncio.Queue()

    def push(self, event: TransportEvent) -> None:
        self._queue.put_nowait(event)

    def close(self) -> None:
        self._queue.put_nowait(None)

    async def events(self):
        while (event := await self._queue.get()) is not None:
            yield event


class ScriptedAsr(FakeAsr):
    """识别结果由测试推入；finish() 结束结果流。"""

    def __init__(self) -> None:
        super().__init__()
        self._queue: asyncio.Queue = asyncio.Queue()

    def push(self, transcript: Transcript) -> None:
        self._queue.put_nowait(transcript)

    async def finish(self) -> None:
        self.finished = True
        self._queue.put_nowait(None)

    async def results(self):
        while (transcript := await self._queue.get()) is not None:
            yield transcript


class FakeTts:
    """把每次合成的文字记下来，并按字数产出对应长度的假音频。"""

    def __init__(self, frames_per_call: int = 2) -> None:
        self.spoken: list[str] = []
        self._frames = frames_per_call

    async def synthesize(self, text: str):
        self.spoken.append(text)
        for _ in range(self._frames):
            yield b"\x33" * BYTES_PER_FRAME
            await asyncio.sleep(0)


class FakeVad:
    """按调用次数吐出预设事件。"""

    def __init__(self, events_by_call: dict[int, VadResult] | None = None) -> None:
        self._events = events_by_call or {}
        self.calls = 0

    def feed(self, pcm: bytes):
        self.calls += 1
        if event := self._events.get(self.calls):
            yield event


def _ctx(**kw):
    defaults = dict(
        call_uuid="u-1", channel_id="c-1", caller_number="1000", direction="inbound"
    )
    defaults.update(kw)
    return CallContext(**defaults)


_DEFAULT_VAD = object()


def _session(conn, *, asr=None, tts=None, vad=_DEFAULT_VAD, **kw):
    # vad=None 是 App 的按住说话模式，不能被 ``or`` 悄悄换成 FakeVad。
    # 持续通话「接通中要等手机送来真声音」（2026-09-30）默认不等：专测门和播报的
    # 用例拿全 0 帧当「安静」，等的话它们永远接不通。专测接通中的用例
    # （test_call_connecting.py）显式传真实的帧数。
    kw.setdefault("call_uplink_ready_frames", 0)
    session = CallSession(
        conn,
        _ctx(),
        asr=asr or FakeAsr(),
        tts=tts or FakeTts(),
        vad=FakeVad() if vad is _DEFAULT_VAD else vad,
        **kw,
    )
    session.player._frame_ms = 1  # 别让测试真的按 20ms 走
    return session


def _audio_frames(n: int) -> list[AudioIn]:
    return [AudioIn(b"\x07" * BYTES_PER_FRAME) for _ in range(n)]


class TestGreeting:
    async def test_greeting_is_spoken_first(self):
        tts = FakeTts()
        session = _session(FakeTransport(), tts=tts, greeting="你好，我在。")
        await session.run()
        assert tts.spoken[0] == "你好，我在。"

    async def test_empty_greeting_is_skipped(self):
        tts = FakeTts()
        session = _session(FakeTransport(), tts=tts, greeting="")
        await session.run()
        assert tts.spoken == []

    async def test_warm_up_silence_precedes_greeting(self):
        conn = FakeTransport()
        session = _session(conn, greeting="喂", answer_delay_seconds=0.1)
        await session.run()
        # 前 5 帧（100ms）应为静音
        assert conn.sent[:5] == [b"\x00" * BYTES_PER_FRAME] * 5

    async def test_audio_reaches_asr_before_the_greeting_finishes(self):
        """读音频必须在预热和问候语之前就开始。

        否则 ASR 连接建立后长时间收不到包，服务端会判超时断开（45000081），
        用户后面说什么都没人听。预热 5 秒 + 问候语 3 秒足以触发。
        """
        asr = FakeAsr()
        fed_when_greeting_started: list[int] = []

        class WatchingTts(FakeTts):
            async def synthesize(self, text):
                fed_when_greeting_started.append(len(asr.fed))
                async for chunk in super().synthesize(text):
                    yield chunk

        conn = FakeTransport(_audio_frames(6))
        session = _session(
            conn, asr=asr, tts=WatchingTts(), greeting="喂", answer_delay_seconds=0.05
        )
        await session.run()

        assert fed_when_greeting_started, "问候语没有被合成"
        assert fed_when_greeting_started[0] > 0, "问候语开始时 ASR 还没收到任何音频"


class TestResponding:
    async def test_definite_transcript_triggers_a_reply(self):
        tts = FakeTts()
        asr = FakeAsr([Transcript(text="帮我看看日志", definite=True)])
        session = _session(FakeTransport(), asr=asr, tts=tts, greeting="")
        await session.run()
        assert tts.spoken == ["我听到你说：帮我看看日志"]

    async def test_partial_transcripts_are_ignored(self):
        tts = FakeTts()
        asr = FakeAsr(
            [
                Transcript(text="帮我", definite=False),
                Transcript(text="帮我看看", definite=False),
            ]
        )
        session = _session(FakeTransport(), asr=asr, tts=tts, greeting="")
        await session.run()
        assert tts.spoken == []

    async def test_blank_transcripts_are_ignored(self):
        tts = FakeTts()
        asr = FakeAsr([Transcript(text="   ", definite=True)])
        session = _session(FakeTransport(), asr=asr, tts=tts, greeting="")
        await session.run()
        assert tts.spoken == []

    async def test_multiple_utterances_each_get_a_reply(self):
        tts = FakeTts()
        asr = FakeAsr(
            [
                Transcript(text="第一句", definite=True),
                Transcript(text="第二句", definite=True),
            ]
        )
        session = _session(FakeTransport(), asr=asr, tts=tts, greeting="")
        await session.run()
        assert len(tts.spoken) == 2

    async def test_responder_returning_none_stays_silent(self):
        async def silent(_text):
            return None

        tts = FakeTts()
        asr = FakeAsr([Transcript(text="随便说说", definite=True)])
        session = _session(
            FakeTransport(), asr=asr, tts=tts, greeting="", responder=silent
        )
        await session.run()
        assert tts.spoken == []

    async def test_responder_failure_is_reported_to_the_caller(self):
        """responder 炸了不能让电话变成哑巴，要说句人话。"""

        async def broken(_text):
            raise RuntimeError("boom")

        tts = FakeTts()
        asr = FakeAsr([Transcript(text="干活", definite=True)])
        session = _session(
            FakeTransport(), asr=asr, tts=tts, greeting="", responder=broken
        )
        await session.run()
        assert len(tts.spoken) == 1
        assert "问题" in tts.spoken[0]

    async def test_echo_responder_quotes_the_input(self):
        assert "你好" in await echo_responder("你好")


class TestBargeIn:
    async def test_disabled_by_default_because_of_echo(self):
        """默认不打断。

        手机听筒的声音会被自己的麦克风拾回来，VAD 分不清那是回声还是用户插话。
        实测通话里所有「播放中检测到说话」全是回声，每次都把 AI 的回复掐断，
        表现为"回复被截断"。
        """
        conn = FakeTransport()
        vad = FakeVad({1: VadResult(VadEvent.SPEECH_START, 100, 0.9)})
        session = _session(conn, vad=vad, greeting="")
        session.player._frame_ms = 2

        play_task = asyncio.create_task(
            session.player.play(b"\x44" * (BYTES_PER_FRAME * 30))
        )
        await asyncio.sleep(0.01)
        session._handle_vad(b"\x07" * BYTES_PER_FRAME)
        result = await play_task

        assert result.name == "COMPLETED", "默认不该被回声打断"

    async def test_speech_start_interrupts_playback_when_enabled(self):
        """显式开启后，用户一开口正在播的语音必须立刻停。"""
        conn = FakeTransport(_audio_frames(3))
        vad = FakeVad({1: VadResult(VadEvent.SPEECH_START, 100, 0.8)})
        session = _session(conn, vad=vad, greeting="", barge_in_enabled=True)

        # 手动摆出"正在播放一段很长的语音"的状态
        long_audio = b"\x44" * (BYTES_PER_FRAME * 500)
        session.player._frame_ms = 2
        play_task = asyncio.create_task(session.player.play(long_audio))
        await asyncio.sleep(0.01)
        assert session.player.is_playing

        session._handle_vad(b"\x07" * BYTES_PER_FRAME)
        result = await play_task

        assert result.name == "INTERRUPTED"
        assert len(conn.sent) < 500

    async def test_no_interrupt_when_not_playing(self):
        session = _session(
            FakeTransport(),
            vad=FakeVad({1: VadResult(VadEvent.SPEECH_START, 10, 0.9)}),
            barge_in_enabled=True,
        )
        session._handle_vad(b"\x01" * BYTES_PER_FRAME)  # 不该抛异常
        assert not session.player.is_playing

    async def test_speech_end_does_not_interrupt(self):
        """断句交给 ASR 的 definite，VAD 的结束事件不该影响播放。"""
        conn = FakeTransport()
        vad = FakeVad({1: VadResult(VadEvent.SPEECH_END, 100, 0.05)})
        session = _session(conn, vad=vad, greeting="", barge_in_enabled=True)
        session.player._frame_ms = 2

        play_task = asyncio.create_task(session.player.play(b"\x44" * (BYTES_PER_FRAME * 20)))
        await asyncio.sleep(0.005)
        session._handle_vad(b"\x07" * BYTES_PER_FRAME)
        result = await play_task
        assert result.name == "COMPLETED"


class TestInboundHandling:
    async def test_audio_is_fed_to_asr(self):
        asr = FakeAsr()
        conn = FakeTransport(_audio_frames(4))
        session = _session(conn, asr=asr, greeting="")
        await session.run()
        assert len(asr.fed) == 4

    async def test_asr_is_finished_when_the_caller_hangs_up(self):
        """挂断后必须收尾，否则最后一句话的定稿结果永远拿不到。"""
        asr = FakeAsr()
        session = _session(FakeTransport(_audio_frames(2)), asr=asr, greeting="")
        await session.run()
        assert asr.finished

    async def test_a_dtmf_event_without_a_handler_does_not_crash(self):
        conn = FakeTransport(
            [
                DtmfIn("5"),
                AudioIn(b"\x09" * BYTES_PER_FRAME),
            ]
        )
        asr = FakeAsr()
        session = _session(conn, asr=asr, greeting="")
        await session.run()
        assert len(asr.fed) == 1  # 只有音频事件被喂给 ASR

    async def test_a_dtmf_event_reaches_the_handler(self):
        """WS 路径的热键按钮走传输层事件进来，必须落到 dtmf_handler。"""
        handled: list[str] = []

        async def handler(digit: str) -> None:
            handled.append(digit)
            return None

        session = _session(
            FakeTransport([DtmfIn("1")]), greeting="", dtmf_handler=handler
        )
        await session.run()
        assert handled == ["1"]


class TestPushToTalk:
    """App 的「按住说话」：按下即打断、松开即端点。"""

    async def test_talk_start_interrupts_playback_even_with_barge_in_off(self):
        """按钮不是 VAD，没有回声误判 —— barge_in 开关不该拦住它。"""
        conn = FakeTransport([TalkStart()])
        session = _session(conn, greeting="", barge_in_enabled=False)
        session.player._frame_ms = 2

        play_task = asyncio.create_task(
            session.player.play(b"\x44" * (BYTES_PER_FRAME * 400))
        )
        await asyncio.sleep(0.01)
        assert session.player.is_playing

        # run() 会读到 TalkStart 并打断
        await session.run()
        result = await play_task
        assert result.name == "INTERRUPTED"
        assert len(conn.sent) < 400

    async def test_talk_end_no_longer_dumps_a_block_of_silence(self):
        """松手不再一次性灌一大块静音——那活交给保活任务按实时节奏喂。

        两个写者往同一条 ASR 上行流里灌，正是 45000081 那次翻车的成因；
        一大块还会把服务端的音频时间轴顶到墙钟前面。
        """
        asr = FakeAsr()
        session = _session(
            FakeTransport([TalkStart(), TalkEnd()]),
            asr=asr,
            greeting="",
            ptt_endpoint_seconds=1.1,
        )
        await session.run()
        # 有 VAD = 电话路径，没有保活任务，所以这里该是干干净净的零
        assert asr.fed == []

    async def test_a_lone_talk_end_injects_nothing(self):
        """没按过 talk_start 的孤立 talk_end 不该往 ASR 灌静音。"""
        asr = FakeAsr()
        session = _session(FakeTransport([TalkEnd()]), asr=asr, greeting="")
        await session.run()
        assert asr.fed == []

    async def test_a_full_turn_start_audio_end(self):
        asr = ScriptedAsr()
        tts = FakeTts()
        conn = ScriptedTransport()
        session = _session(
            conn, asr=asr, tts=tts, vad=None, greeting="", ptt_endpoint_seconds=0.01
        )
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        conn.push(TalkEnd())
        await asyncio.sleep(0.02)
        asr.push(Transcript(text="看下磁盘", definite=True))
        await asyncio.sleep(0.05)
        conn.close()
        await run
        # 两帧真实音频进了 ASR（保活静音按 100ms 一片，这么短的用例里未必赶上）
        assert [f for f in asr.fed if set(f) == {7}] == [
            b"\x07" * BYTES_PER_FRAME
        ] * 2
        assert tts.spoken == ["我听到你说：看下磁盘"]


class TestPushToTalkWatchdog:
    """客户端的 ``talk_end`` 丢了一次，服务端不能就这么一直录下去。

    这是最后一道防线。按下和松开全由客户端说了算，而 App 那头的手势被系统
    手势抢走时 SwiftUI 不给任何取消回调——真机上就是「从底部上滑退出 App，
    蹭到了说话按钮，退出之后手机还在录、还在往网关送音频」。客户端那头怎么
    修都可能再出别的 bug，所以服务端自己必须有个上限。
    """

    def _held(self, monkeypatch, *, limit: float = 0.05, grace: float = 0.02):
        from voice_gateway import session as session_mod

        monkeypatch.setattr(session_mod, "PTT_FLUSH_GRACE_SECONDS", grace)
        asr, tts, conn = ScriptedAsr(), FakeTts(), ScriptedTransport()
        session = _session(
            conn,
            asr=asr,
            tts=tts,
            vad=None,
            greeting="",
            ptt_endpoint_seconds=0.01,
            max_ptt_seconds=limit,
        )
        return session, asr, tts, conn

    async def test_holding_past_the_limit_counts_as_a_release(self, monkeypatch):
        """按住不松超过上限：服务端自己当作松开，并且说清楚为什么。"""
        session, _asr, _tts, conn = self._held(monkeypatch)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(TalkStart())
            await asyncio.sleep(0.01)
            assert session._ptt_active, "前提：按下了就该是按着的状态"
            # 保活节拍器 100ms 一拍，那道闸挂在它上面，等够两三拍。
            await asyncio.sleep(0.25)
            assert not session._ptt_active
            conn.close()
            await run
        overdue = [e for e in logs if "按住说话超过上限" in e["event"]]
        assert overdue, "替他松手这件事必须留下痕迹"
        # warning 不是 info：走到这儿说明客户端真丢了一帧，是 bug 的痕迹，
        # 混在一堆 info 里等于没记。
        assert overdue[0]["log_level"] == "warning"

    async def test_what_was_said_before_the_watchdog_still_gets_acted_on(
        self, monkeypatch
    ):
        """超时那条路走的是「当作松开」，不是「丢掉这一段」。

        用户按住说完了话、客户端那一帧 talk_end 才丢的——把攒下的定稿扔掉
        的话，他说的话就白说了，而他完全不知道发生过什么。
        """
        session, asr, tts, conn = self._held(monkeypatch)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="看下磁盘", definite=True))
        await asyncio.sleep(0.3)
        assert tts.spoken == ["我听到你说：看下磁盘"]
        conn.close()
        await run

    async def test_audio_after_the_watchdog_goes_back_to_being_dropped(
        self, monkeypatch
    ):
        """松开之后回声闸要重新合上——这才是「真的停下来了」。

        只把标志位翻回去而音频照进 ASR 的话，这道闸等于没加。
        """
        session, asr, _tts, conn = self._held(monkeypatch)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.25)
        assert not session._ptt_active
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        await asyncio.sleep(0.05)
        conn.close()
        await run
        assert [f for f in asr.fed if set(f) == {7}] == [], "松开之后的音频不该进 ASR"

    async def test_a_normal_release_never_trips_the_watchdog(self, monkeypatch):
        """正常按一下松一下，那行 warning 一次都不该出现。"""
        session, _asr, _tts, conn = self._held(monkeypatch, limit=5.0)
        with capture_logs() as logs:
            run = asyncio.create_task(session.run())
            conn.push(TalkStart())
            await asyncio.sleep(0.01)
            conn.push(TalkEnd())
            await asyncio.sleep(0.25)
            conn.close()
            await run
        assert not [e for e in logs if "按住说话超过上限" in e["event"]]
        assert not session._ptt_active


class TestAsrRequestLifecycle:
    """一次「按住说话」= 一条 ASR 请求，空闲时什么都没有。

    **这组测试守的是钱。** 这里以前是「空闲期一直往 ASR 喂静音」的保活：火山
    流式 ASR 久不收包就判会话结束（45000081），所以只好按 1:1 的实时节奏喂
    静音把会话吊着。代价是 App 只要连着就在烧火山的音频时长 —— 2026-09-17
    把用户的**终身**配额烧光了：日志里「服务端已消化秒」最大 45236 秒
    （12.6 小时），而真实说话累计只有百来秒；用户一度同时挂着两条连接，
    就是两份时长在烧。

    现在按下才开请求、松手就收。空闲时根本没有会话，45000081 那个老 bug
    也就无从谈起 —— 不存在的会话不会超时。
    """

    def _fast(self, monkeypatch, tick_ms: int = 20):
        from voice_gateway import session as session_mod

        monkeypatch.setattr(session_mod, "PTT_TICK_MS", tick_ms)

    async def test_an_idle_session_feeds_nothing_at_all(self, monkeypatch):
        """这条就是那 45236 秒的墓志铭：没人按按钮，一个字节都不该出去。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, vad=None, greeting="")
        run = asyncio.create_task(session.run())
        await asyncio.sleep(0.15)
        conn.close()
        await run
        assert asr.fed == [], f"空闲期还在往 ASR 喂东西：{len(asr.fed)} 片"

    async def test_an_idle_session_opens_no_request(self, monkeypatch):
        """空闲时连请求都不该有——没有会话，自然没有可烧的时长。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, vad=None, greeting="")
        run = asyncio.create_task(session.run())
        await asyncio.sleep(0.15)
        conn.close()
        await run
        assert asr.utterances == 0
        assert asr.utterance_open is False

    async def test_pressing_opens_a_request_once_audio_arrives(self, monkeypatch):
        """按下之后第一帧音频到了才开请求（2026-09-28）。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", ptt_endpoint_seconds=0.01
        )
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.03)
        assert asr.utterances == 0, "还一帧音频都没到，不该先开请求"
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        await asyncio.sleep(0.03)
        assert asr.utterances == 1
        assert asr.utterance_open is True
        conn.close()
        await run

    async def test_releasing_closes_the_request(self, monkeypatch):
        """松手就收：不收的话空闲期又回到「吊着一条会话」那个烧钱的形状。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", ptt_endpoint_seconds=0.01
        )
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        await asyncio.sleep(0.03)
        conn.push(TalkEnd())
        await asyncio.sleep(0.06)
        assert asr.utterance_open is False
        conn.close()
        await run

    async def test_each_press_gets_its_own_request(self, monkeypatch):
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", ptt_endpoint_seconds=0.01
        )
        run = asyncio.create_task(session.run())
        for _ in range(3):
            conn.push(TalkStart())
            conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
            await asyncio.sleep(0.03)
            conn.push(TalkEnd())
            await asyncio.sleep(0.05)
        conn.close()
        await run
        assert asr.utterances == 3

    async def test_a_lone_talk_end_opens_nothing(self, monkeypatch):
        """没按过 talk_start 的孤立 talk_end 不该凭空开出一条请求来。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, vad=None, greeting="")
        run = asyncio.create_task(session.run())
        conn.push(TalkEnd())
        await asyncio.sleep(0.05)
        conn.close()
        await run
        assert asr.utterances == 0

    async def test_the_recording_only_holds_what_the_user_said(
        self, monkeypatch, tmp_path
    ):
        """录音里只该有用户真说过的话，时间轴才对得上。"""
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(
            conn, asr=asr, vad=None, greeting="", recordings_dir=tmp_path
        )
        run = asyncio.create_task(session.run())
        await asyncio.sleep(0.1)  # 空闲期，什么都不该发生
        conn.push(TalkStart())
        conn.push(AudioIn(b"\x07" * BYTES_PER_FRAME))
        await asyncio.sleep(0.02)
        conn.push(TalkEnd())
        conn.close()
        await run

        wavs = list(tmp_path.glob("*.wav"))
        assert len(wavs) == 1
        with wave.open(str(wavs[0]), "rb") as f:
            pcm = f.readframes(f.getnframes())
        assert pcm == b"\x07" * BYTES_PER_FRAME

    async def test_the_phone_path_is_untouched(self, monkeypatch):
        """电话路径没有按钮，也就没有按下/松手这回事。

        SIP 那条链路目前仍是活的生产服务，不能被这次止血顺手改掉。
        """
        self._fast(monkeypatch)
        asr, conn = FakeAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, greeting="")  # 默认带 FakeVad
        run = asyncio.create_task(session.run())
        await asyncio.sleep(0.12)
        conn.close()
        await run
        assert asr.fed == []
        assert asr.utterances == 0

    async def test_nothing_is_fed_after_finish(self, monkeypatch):
        """收工时要停干净。结束包之后再冒出音频包，服务端直接报错。"""
        self._fast(monkeypatch)

        class WatchfulAsr(FakeAsr):
            def __init__(self):
                super().__init__()
                self.fed_after_finish = 0

            async def feed(self, pcm: bytes) -> None:
                if self.finished:
                    self.fed_after_finish += 1
                await super().feed(pcm)

        asr, conn = WatchfulAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, vad=None, greeting="")
        run = asyncio.create_task(session.run())
        await asyncio.sleep(0.1)
        conn.close()
        await run
        await asyncio.sleep(0.08)
        assert asr.fed_after_finish == 0


class TestPushToTalkEndpoint:
    """按住说话模式里，按钮才是端点：按住期间的定稿攒着，松手后一起行动。"""

    def _ptt(self, monkeypatch, grace: float = 0.05):
        from voice_gateway import session as session_mod

        monkeypatch.setattr(session_mod, "PTT_FLUSH_GRACE_SECONDS", grace)
        asr, tts, conn = ScriptedAsr(), FakeTts(), ScriptedTransport()
        session = _session(
            conn, asr=asr, tts=tts, vad=None, greeting="", ptt_endpoint_seconds=0.01
        )
        return session, asr, tts, conn

    async def test_definite_while_holding_waits_for_release(self, monkeypatch):
        """中途停顿让 ASR 提前定稿，不能把半句话派出去。"""
        session, asr, tts, conn = self._ptt(monkeypatch)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="把 README", definite=True))
        await asyncio.sleep(0.05)
        assert tts.spoken == [], "还按着呢，不该行动"

        conn.push(TalkEnd())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="改一下", definite=True))
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：把 README改一下"]
        conn.close()
        await run

    async def test_release_without_a_tail_acts_after_grace(self, monkeypatch):
        """松手前 ASR 已经把话定稿完了，尾巴不会再来——超时后用攒下的行动。"""
        session, asr, tts, conn = self._ptt(monkeypatch, grace=0.05)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="看下磁盘", definite=True))
        await asyncio.sleep(0.01)
        conn.push(TalkEnd())
        await asyncio.sleep(0.02)
        assert tts.spoken == [], "宽限期内还在等尾巴"
        await asyncio.sleep(0.1)
        assert tts.spoken == ["我听到你说：看下磁盘"]
        conn.close()
        await run

    async def test_repress_within_grace_continues_the_same_utterance(self, monkeypatch):
        session, asr, tts, conn = self._ptt(monkeypatch, grace=0.2)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="把 README", definite=True))
        conn.push(TalkEnd())
        await asyncio.sleep(0.02)
        conn.push(TalkStart())  # 宽限期内又按下：续上一句
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="改一下", definite=True))
        conn.push(TalkEnd())
        await asyncio.sleep(0.01)
        asr.push(Transcript(text="谢谢", definite=True))
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：把 README改一下谢谢"]
        conn.close()
        await run

    async def test_release_with_nothing_heard_stays_silent(self, monkeypatch):
        session, _asr, tts, conn = self._ptt(monkeypatch, grace=0.02)
        run = asyncio.create_task(session.run())
        conn.push(TalkStart())
        conn.push(TalkEnd())
        await asyncio.sleep(0.1)
        assert tts.spoken == []
        conn.close()
        await run


class TestVadIsOptional:
    """App 路径传 vad=None：按钮给出开口与端点，没有可判的东西。"""

    async def test_audio_outside_a_press_is_dropped(self):
        """没按着按钮送来的音频不进 ASR——这是回声环路的入口。

        实测：Mac 上扬声器里的「收到，我这就去办」被麦克风录回去，当成新指令
        派了两单。
        """
        asr = FakeAsr()
        session = _session(
            FakeTransport(_audio_frames(3)), asr=asr, vad=None, greeting=""
        )
        await session.run()
        assert asr.fed == []

    async def test_audio_during_a_press_reaches_asr(self):
        asr = FakeAsr()
        session = _session(
            FakeTransport([TalkStart(), *_audio_frames(3)]),
            asr=asr,
            vad=None,
            greeting="",
        )
        await session.run()
        assert len(asr.fed) == 3

    async def test_phone_path_with_a_vad_has_no_gate(self):
        asr = FakeAsr()
        session = _session(FakeTransport(_audio_frames(3)), asr=asr, greeting="")
        await session.run()
        assert len(asr.fed) == 3

    async def test_no_vad_means_no_barge_in_from_audio(self):
        """没有 VAD 就不该有声学打断 —— 打断只能来自 TalkStart。"""
        conn = FakeTransport(_audio_frames(3))
        session = _session(conn, vad=None, greeting="", barge_in_enabled=True)
        session.player._frame_ms = 2

        play_task = asyncio.create_task(
            session.player.play(b"\x44" * (BYTES_PER_FRAME * 40))
        )
        await session.run()
        result = await play_task
        assert result.name == "COMPLETED"


class TestSubtitleHooks:
    """字幕/回复钩子：App 靠它显示「听到了什么、答了什么」。"""

    async def test_on_asr_gets_partials_and_finals(self):
        seen: list[tuple[str, bool]] = []

        async def on_asr(t: Transcript) -> None:
            seen.append((t.text, t.definite))

        asr = FakeAsr(
            [
                Transcript(text="看下", definite=False),
                Transcript(text="看下日志", definite=True),
            ]
        )
        session = _session(FakeTransport(), asr=asr, greeting="", on_asr=on_asr)
        await session.run()
        assert seen == [("看下", False), ("看下日志", True)]

    async def test_say_hooks_bracket_each_spoken_line(self):
        events: list[str] = []

        async def on_say_start(text: str) -> None:
            events.append(f"start:{text}")

        async def on_say_end() -> None:
            events.append("end")

        asr = FakeAsr([Transcript(text="干活", definite=True)])
        session = _session(
            FakeTransport(),
            asr=asr,
            greeting="喂",
            on_say_start=on_say_start,
            on_say_end=on_say_end,
        )
        await session.run()
        # 问候语一对，回复一对，且严格 start/end 交替
        assert events[0] == "start:喂"
        assert events[1] == "end"
        assert events[-2].startswith("start:")
        assert events[-1] == "end"

    async def test_a_broken_hook_does_not_kill_the_call(self):
        async def boom(_t: Transcript) -> None:
            raise RuntimeError("hook 挂了")

        asr = FakeAsr([Transcript(text="干活", definite=True)])
        tts = FakeTts()
        session = _session(
            FakeTransport(), asr=asr, tts=tts, greeting="", on_asr=boom
        )
        await session.run()  # 不该抛
        assert tts.spoken == ["我听到你说：干活"]


class TestRecording:
    async def test_inbound_audio_is_saved(self, tmp_path):
        conn = FakeTransport(_audio_frames(4))
        session = _session(conn, greeting="", recordings_dir=tmp_path)
        await session.run()

        files = list(tmp_path.glob("*.wav"))
        assert len(files) == 1
        with wave.open(str(files[0]), "rb") as wav:
            assert wav.getframerate() == 8000
            assert wav.readframes(wav.getnframes()) == b"\x07" * (BYTES_PER_FRAME * 4)

    async def test_filename_carries_the_call_uuid(self, tmp_path):
        session = _session(
            FakeTransport(_audio_frames(1)), greeting="", recordings_dir=tmp_path
        )
        await session.run()
        assert list(tmp_path.glob("*u-1*.wav"))

    async def test_nothing_written_without_a_directory(self, tmp_path):
        session = _session(FakeTransport(_audio_frames(2)), greeting="")
        await session.run()
        assert list(tmp_path.glob("*.wav")) == []

    async def test_silent_call_writes_no_file(self, tmp_path):
        session = _session(FakeTransport([]), greeting="", recordings_dir=tmp_path)
        await session.run()
        assert list(tmp_path.glob("*.wav")) == []


class TestResilience:
    async def test_tts_failure_does_not_kill_the_call(self):
        class BrokenTts:
            async def synthesize(self, text):
                raise RuntimeError("合成挂了")
                yield b""  # pragma: no cover

        asr = FakeAsr([Transcript(text="干活", definite=True)])
        session = _session(FakeTransport(), asr=asr, tts=BrokenTts(), greeting="")
        await session.run()  # 不该抛出
        assert asr.finished

    @pytest.mark.parametrize("frame_count", [0, 1, 50])
    async def test_handles_any_amount_of_inbound_audio(self, frame_count):
        session = _session(FakeTransport(_audio_frames(frame_count)), greeting="")
        await session.run()


class TestSilenceIsAlwaysExplained:
    """「播报中途没声音了」必须在日志里留下痕迹。

    这一层是用户唯一的排障入口 —— 电话那头听到的静默，如果日志里什么都
    没有，就永远查不出是哪一类。
    """

    async def test_empty_text_is_logged_instead_of_silently_dropped(self):
        """稿子被清洗成空串时不能一声不吭地返回。

        `say()` 开头的 ``if not text.strip(): return`` 不留任何日志，于是
        「它没念」和「它念了但没传出去」在日志上完全一样，无从区分。
        """
        conn = FakeTransport()
        session = _session(conn)

        with capture_logs() as logs:
            await session.say("   ")

        assert "没有内容可念" in [entry["event"] for entry in logs]
        assert conn.sent == [], "空稿子不该推出任何音频"

    async def test_peer_hangup_is_not_reported_as_a_failure(self):
        """用户在播报途中挂断是正常结束，不是故障。

        实测 62 通电话里有 7 次这样的 traceback，全是正常挂断被记成 error，
        把日志污染得像是「老是出错」，真正的故障反而淹没在里面。
        """

        class HangsUpMidPlayback(FakeTransport):
            async def send_frame(self, pcm_frame: bytes) -> None:
                raise ConnectionResetError("Connection lost")

        session = _session(HangsUpMidPlayback())

        with capture_logs() as logs:
            await session.say("很长的一段汇报")

        events = [entry["event"] for entry in logs]
        assert "合成或播放失败" not in events, "正常挂断不该记成失败"
        assert "对端已挂断，停止播报" in events
        levels = {e["log_level"] for e in logs if e["event"] == "对端已挂断，停止播报"}
        assert levels == {"info"}

    async def test_a_real_failure_is_still_reported(self):
        """边界另一侧：真正的合成故障照样要留 traceback。"""

        class BrokenTts:
            async def synthesize(self, text):
                raise RuntimeError("合成挂了")
                yield b""  # pragma: no cover

        session = _session(FakeTransport(), tts=BrokenTts())

        with capture_logs() as logs:
            await session.say("汇报")

        assert "合成或播放失败" in [entry["event"] for entry in logs]


class TestSayTally:
    """每念一句都要留下一行可核对的账（M7）。

    用户反馈「经常只有文字、没有声音」。这个症状有三种完全不同的病因，
    而在改这一版之前它们在日志上长得一模一样：

    1. TTS 一个字节都没合成出来（火山那边超时/报错）；
    2. 合成了，但一帧都没推下去（传输断了）；
    3. 推下去了，App 那头没播（引擎停着、被 stash 吞了）。

    服务端这头数「合成字节 / 发出帧」，App 那头数收到多少字节
    （`PlaybackTally`），两个数一对，三种病因当场分家。
    """

    async def test_normal_utterance_logs_bytes_and_frames(self):
        conn = FakeTransport()
        session = _session(conn, tts=FakeTts(frames_per_call=3))

        with capture_logs() as logs:
            await session.say("汇报一下")

        tally = [e for e in logs if e["event"] == "这句念完"]
        assert len(tally) == 1, "一句只该有一行账"
        assert tally[0]["合成字节"] == 3 * BYTES_PER_FRAME
        assert tally[0]["发出帧"] == 3
        assert tally[0]["结果"] == "COMPLETED"
        assert tally[0]["字数"] == len("汇报一下")

    async def test_tts_that_yields_nothing_is_a_warning_not_an_info(self):
        """N=0 那一行必须是 warning —— 它是「服务端压根没出声」的铁证，
        混在一堆 info 里就等于没有。"""

        class SilentTts:
            async def synthesize(self, text):
                return
                yield b""  # pragma: no cover

        conn = FakeTransport()
        session = _session(conn, tts=SilentTts())

        with capture_logs() as logs:
            await session.say("本该念出来的一句")

        hit = [e for e in logs if e["event"].startswith("念完了但一个字节")]
        assert hit, "TTS 空转必须自己喊出来"
        assert hit[0]["log_level"] == "warning"
        assert hit[0]["合成字节"] == 0
        assert hit[0]["发出帧"] == 0
        assert conn.sent == []

    async def test_frames_sent_is_per_utterance_not_cumulative(self):
        """两句话各算各的账。累计的话第二句永远看不出自己有没有出声。"""
        conn = FakeTransport()
        session = _session(conn, tts=FakeTts(frames_per_call=2))

        with capture_logs() as logs:
            await session.say("第一句")
            await session.say("第二句")

        tallies = [e for e in logs if e["event"] == "这句念完"]
        assert [t["发出帧"] for t in tallies] == [2, 2]

    async def test_interrupted_utterance_says_so(self):
        """被打断和念完要分得开：用户听到半句和听到整句是两回事。"""
        conn = FakeTransport()
        session = _session(conn, tts=FakeTts(frames_per_call=40))

        async def interrupt_soon():
            await asyncio.sleep(0)
            session.player.interrupt()

        with capture_logs() as logs:
            await asyncio.gather(session.say("很长的一段"), interrupt_soon())

        tally = [e for e in logs if e["event"] == "这句念完"][0]
        assert tally["结果"] == "INTERRUPTED"
        assert tally["发出帧"] < 40
