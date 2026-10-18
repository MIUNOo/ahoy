# SPDX-License-Identifier: AGPL-3.0-only
"""持续通话（2026-09-28）：同一条会话在按住说话和持续通话之间切换，
VAD 门决定哪几段送 ASR，agent 说话时门关着。

**第一条守的是钱**：通话里没人说话时，一条 ASR 请求都不许开、一个字节都不许送。
"""

from __future__ import annotations

import asyncio

from test_session import FakeTts, ScriptedAsr, ScriptedTransport, _session

from voice_gateway.asr import Transcript
from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.transport import AudioIn, CallEnd, CallStart, TalkEnd, TalkStart

VOICE = b"\x01" * BYTES_PER_FRAME
QUIET = b"\x00" * BYTES_PER_FRAME


class FakeCallVad:
    """每帧看第一个字节：1 = 有人声。和真 VAD 一样只在 feed 时更新状态。"""

    def __init__(self) -> None:
        self.is_speaking = False
        self.resets = 0

    def feed(self, pcm):
        self.is_speaking = pcm[:1] == b"\x01"
        return iter(())

    def reset(self):
        self.resets += 1
        self.is_speaking = False


class SlowTts(FakeTts):
    """一句话念很久，好在念的过程中往里灌音频。"""

    def __init__(self, frames: int = 200) -> None:
        super().__init__(frames_per_call=frames)


async def _settle(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


def _call_session(conn, *, asr, tts=None, states=None, **kw):
    async def on_state(active, phase):
        if states is not None:
            states.append((active, phase))

    kw.setdefault("call_hangover_ms", 100)  # 5 帧
    kw.setdefault("call_preroll_ms", 60)  # 3 帧
    kw.setdefault("call_unmute_guard_ms", 0)
    return _session(
        conn,
        asr=asr,
        tts=tts or FakeTts(),
        vad=None,
        greeting="",
        ptt_endpoint_seconds=0.01,
        call_vad_factory=FakeCallVad,
        call_greeting="在呢，你说。",
        on_call_state=on_state,
        **kw,
    )


class TestSilenceCostsNothing:
    async def test_a_silent_call_opens_no_asr_request(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(200):
            conn.push(AudioIn(QUIET))
        await _settle(300)
        assert session.call_active
        assert asr.utterances == 0
        assert asr.fed == []
        conn.close()
        await run


class TestGateDrivesAsr:
    async def test_voice_opens_with_preroll_and_pause_closes(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        states: list = []
        session = _call_session(conn, asr=asr, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(10):
            conn.push(AudioIn(QUIET))
        for _ in range(4):
            conn.push(AudioIn(VOICE))
        for _ in range(5):
            conn.push(AudioIn(QUIET))
        await _settle(200)
        assert asr.utterances == 1
        assert not asr.utterance_open, "停顿够久了，这条请求该收掉"
        fed = b"".join(asr.fed)
        # 3 帧预录 + 4 帧人声 + 5 帧停顿
        assert len(fed) == 12 * BYTES_PER_FRAME
        assert fed.startswith(QUIET * 3 + VOICE)
        assert states[0] == (True, "listening")
        conn.close()
        await run

    async def test_what_was_said_gets_acted_on(self):
        asr, conn, tts = ScriptedAsr(), ScriptedTransport(), FakeTts()
        states: list = []
        session = _call_session(conn, asr=asr, tts=tts, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for pcm in [VOICE] * 3 + [QUIET] * 5:
            conn.push(AudioIn(pcm))
        await _settle(100)
        asr.push(Transcript(text="看下磁盘", definite=True))
        await asyncio.sleep(0.05)
        assert tts.spoken == ["我听到你说：看下磁盘"]
        phases = [p for active, p in states if active]
        assert "thinking" in phases and "speaking" in phases
        assert states[-1] == (True, "listening")
        conn.close()
        await run


class TestHalfDuplex:
    async def test_voice_while_agent_speaks_is_not_sent(self):
        """agent 在说话时录到的多半是它自己的回声：不当指令，也不花钱。"""
        asr, conn = ScriptedAsr(), ScriptedTransport()
        tts = SlowTts()
        session = _call_session(conn, asr=asr, tts=tts)
        session.player._frame_ms = 5
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=True))
        await asyncio.sleep(0.02)
        assert tts.spoken == ["在呢，你说。"]
        assert session.player.is_playing
        for _ in range(50):
            conn.push(AudioIn(VOICE))
        await _settle(200)
        assert asr.utterances == 0
        assert asr.fed == []
        conn.close()
        await run

    async def test_echo_guard_after_speaking(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr, call_unmute_guard_ms=10_000)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=True))
        await asyncio.sleep(0.05)  # 问候念完
        for _ in range(20):
            conn.push(AudioIn(VOICE))
        await _settle(100)
        assert asr.utterances == 0, "刚念完，回声保护期内不开门"
        conn.close()
        await run


class TestSwitching:
    async def test_greet_flag(self):
        asr, conn, tts = ScriptedAsr(), ScriptedTransport(), FakeTts()
        session = _call_session(conn, asr=asr, tts=tts)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await asyncio.sleep(0.02)
        assert tts.spoken == []
        conn.close()
        await run

    async def test_call_end_goes_back_to_push_to_talk(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        states: list = []
        session = _call_session(conn, asr=asr, states=states)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(CallEnd())
        for _ in range(20):
            conn.push(AudioIn(VOICE))
        await _settle(100)
        assert not session.call_active
        assert states[-1] == (False, "listening")
        assert asr.utterances == 0, "挂了之后没按住，音频一律丢"
        conn.close()
        await run

    async def test_hanging_up_mid_sentence_closes_the_request(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        for _ in range(3):
            conn.push(AudioIn(VOICE))
        await _settle(50)
        assert asr.utterance_open
        conn.push(CallEnd())
        await _settle(50)
        assert not asr.utterance_open
        conn.close()
        await run

    async def test_talk_start_is_ignored_during_a_call(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(TalkStart())
        conn.push(AudioIn(QUIET))
        conn.push(TalkEnd())
        await _settle(50)
        assert asr.utterances == 0
        conn.close()
        await run

    async def test_call_start_is_ignored_without_a_vad_factory(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _session(conn, asr=asr, vad=None, greeting="")
        run = asyncio.create_task(session.run())
        conn.push(CallStart())
        await _settle(20)
        assert not session.call_active
        conn.close()
        await run

    async def test_vad_is_reused_and_reset_across_calls(self):
        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        conn.push(CallEnd())
        conn.push(CallStart(greet=False))
        await _settle(50)
        assert session._call_vad.resets == 1
        conn.close()
        await run

    async def test_long_idle_in_a_call_does_not_end_the_session(self):
        """持续通话里人很久不说话是正常的；MAX_CALL_SECONDS 那道闸不能把它掐了。"""
        import voice_gateway.session as session_mod

        asr, conn = ScriptedAsr(), ScriptedTransport()
        session = _call_session(conn, asr=asr)
        run = asyncio.create_task(session.run())
        conn.push(CallStart(greet=False))
        await _settle(20)
        session._last_activity -= session_mod.MAX_CALL_SECONDS + 5
        for _ in range(5):
            conn.push(AudioIn(QUIET))
        await _settle(50)
        assert not run.done()
        conn.close()
        await run
