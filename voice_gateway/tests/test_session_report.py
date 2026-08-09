"""汇报期间的保护：不被指令打断，而且指令不会因此丢掉。

用户反馈"汇报中途就结束，听不到完整的内容"。真因是 TTS 断线后静默截断
（见 test_tts_reconnect.py），但用户同时提了一条明确要求：汇报的时候不接收
他这边的指令。

这里要同时守住两件相反的事：

- 汇报播到一半不能被任何指令抢走音频通道
- 用户在汇报期间按的键**不能丢**。丢了就回到之前那个坑："按 1 批准了，
  他却说没有要批准的任务" —— 用户会认为热键又坏了。

所以是「押后」而不是「丢弃」：汇报期间收到的按键存起来，念完再处理。
"""

from __future__ import annotations

import asyncio

import pytest

from voice_gateway.asr import Transcript
from voice_gateway.audiosocket import Frame, FrameType
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.registry import CallContext
from voice_gateway.session import CallSession


class FakeConnection:
    def __init__(self, incoming: list[Frame] | None = None) -> None:
        self._incoming = incoming or []
        self.sent: list[bytes] = []

    async def frames(self):
        for frame in self._incoming:
            yield frame
            await asyncio.sleep(0)

    async def send_frame(self, pcm_frame: bytes) -> None:
        self.sent.append(pcm_frame)

    async def hangup(self) -> None:
        pass


class FakeAsr:
    def __init__(self, transcripts: list[Transcript] | None = None) -> None:
        self._transcripts = transcripts or []
        self.finished = False

    async def feed(self, pcm: bytes) -> None:
        pass

    async def finish(self) -> None:
        self.finished = True

    async def results(self):
        for transcript in self._transcripts:
            yield transcript
            await asyncio.sleep(0)


class SlowTts:
    """按字数产出音频，慢到足以让"汇报进行中"这个窗口真实存在。"""

    def __init__(self, frames: int = 6) -> None:
        self.spoken: list[str] = []
        self._frames = frames

    async def synthesize(self, text: str):
        self.spoken.append(text)
        for _ in range(self._frames):
            yield b"\x33" * BYTES_PER_FRAME
            await asyncio.sleep(0)


class FakeVad:
    def feed(self, pcm: bytes):
        return []


def _session(*, tts=None, asr=None, conn=None, **kw):
    session = CallSession(
        conn or FakeConnection(),
        CallContext(
            call_uuid="u-1",
            channel_id="c-1",
            caller_number="1000",
            direction="outbound",
        ),
        asr=asr or FakeAsr(),
        tts=tts or SlowTts(),
        vad=FakeVad(),
        **kw,
    )
    session.player._frame_ms = 1
    return session


class TestReportIsNotInterrupted:
    async def test_digit_pressed_during_a_report_is_handled_after_it(self):
        handled: list[str] = []
        spoken_when_pressed: list[int] = []
        tts = SlowTts(frames=8)

        async def dtmf_handler(digit: str) -> str:
            handled.append(digit)
            spoken_when_pressed.append(len(tts.spoken))
            return None

        session = _session(
            tts=tts,
            greeting="项目现状如下。",
            greeting_is_report=True,
            dtmf_handler=dtmf_handler,
        )

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("1")

        await asyncio.gather(session.run(), press_midway())

        assert handled == ["1"], "按键不能丢 —— 丢了用户会以为热键坏了"
        assert spoken_when_pressed == [1], "必须等汇报念完才处理"

    async def test_report_audio_is_delivered_in_full(self):
        """汇报期间来了按键，音频量也不能少一帧。"""
        tts = SlowTts(frames=8)
        conn = FakeConnection()

        async def dtmf_handler(digit: str) -> str:
            return None

        session = _session(
            tts=tts,
            conn=conn,
            greeting="很长的汇报。",
            greeting_is_report=True,
            dtmf_handler=dtmf_handler,
        )

        async def press_midway():
            await asyncio.sleep(0)
            await session.on_dtmf("1")

        await asyncio.gather(session.run(), press_midway())

        assert len(conn.sent) == 8, "汇报的每一帧都要送出去"

    async def test_speech_during_a_report_does_not_trigger_a_reply(self):
        """汇报期间说的话不当指令 —— 多半也就是听筒里的回声。"""
        asked: list[str] = []

        async def responder(text: str) -> str:
            asked.append(text)
            return "好的"

        asr = FakeAsr([Transcript(text="喂", definite=True)])
        session = _session(
            asr=asr,
            greeting="汇报内容。",
            greeting_is_report=True,
            responder=responder,
        )
        await session.run()

        assert asked == [], "汇报期间不该把用户的话当指令"


class TestCompletionNotice:
    """每段汇报都要有明确的结束语。

    电话里没有进度条，用户分不清"念完了"和"断了" —— 这次的反馈正是从
    "有的时候在汇报中途就结束"开始的，而其中一部分其实是正常念完的短汇报。
    """

    def test_a_report_is_signed_off(self):
        from voice_gateway.__main__ import REPORT_DONE, finish_report

        assert finish_report("改了三个文件。").endswith(REPORT_DONE)

    def test_the_original_text_is_kept(self):
        from voice_gateway.__main__ import finish_report

        assert finish_report("改了三个文件。").startswith("改了三个文件。")

    def test_an_empty_report_is_still_signed_off(self):
        from voice_gateway.__main__ import REPORT_DONE, finish_report

        assert finish_report("") == REPORT_DONE
        assert finish_report("   ") == REPORT_DONE

    def test_it_is_not_appended_twice(self):
        """补报会把多条汇报串起来念，别让结束语叠罗汉。"""
        from voice_gateway.__main__ import finish_report

        once = finish_report("改了三个文件。")
        assert finish_report(once) == once


class TestOrdinaryCallsAreUnaffected:
    async def test_a_plain_greeting_still_accepts_commands(self):
        """普通呼入的问候语不设防，否则会把用户抢答的指令吞掉。"""
        asked: list[str] = []

        async def responder(text: str) -> str:
            asked.append(text)
            return None

        asr = FakeAsr([Transcript(text="干活", definite=True)])
        session = _session(asr=asr, greeting="你好，我在。", responder=responder)
        await session.run()

        assert asked == ["干活"]
