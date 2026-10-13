"""持续通话里的临时静音（2026-10-13，``mute {muted}`` 帧）。

用户拍板的规则：

- 静音期间 App 不送麦克风音频（零 ASR 花费）；网关万一还收到帧，没按着按住打断的
  一律扔掉、不喂 VAD；
- 静音那一刻门还开着 = 这句没说完：走挂断时的丢弃路，不派、不等定稿、ASR 请求取消；
- 门和 VAD 回到干净状态、预录缓冲清空：恢复之后的第一句不许带上静音之前的音频；
- 按住打断在静音期间照样送（明确的意图）；
- 挂断、新的一通电话都回到不静音；
- 网关在 ``call_state.capabilities`` / ``status.capabilities`` 里报 ``mute``。
"""

from __future__ import annotations

import asyncio
import json

from test_hangup_redial import _asker, _call, _pause, _speak
from test_session_call import QUIET, VOICE, _settle
from test_stale_report import Timeline, _until
from test_ws_server import FakeServerConn, _drain

from voice_gateway import ws_server
from voice_gateway.asr import Transcript
from voice_gateway.gate import SpeechGate
from voice_gateway.transport import AudioIn, CallEnd, CallStart, Mute, TalkEnd, TalkInterrupt
from voice_gateway.ws_server import GATEWAY_CAPABILITIES, WsConnection

# 和 VOICE 一样是人声（第一个字节 = 1），但内容认得出来：用来查它有没有被送进 ASR。
STALE = b"\x01\x07" * (len(VOICE) // 2)


def _fed(asr) -> bytes:
    return b"".join(asr.fed)


class TestMuteFrame:
    async def test_mute_frames_become_mute_events(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "mute", "muted": True}),
                json.dumps({"type": "mute", "muted": False}),
            ]
        )
        assert await _drain(fake) == [Mute(muted=True), Mute(muted=False)]

    async def test_a_non_boolean_muted_is_ignored(self):
        fake = FakeServerConn(
            [
                json.dumps({"type": "mute", "muted": "false"}),
                json.dumps({"type": "mute"}),
            ]
        )
        assert await _drain(fake) == []

    async def test_capability_is_advertised(self):
        assert "mute" in GATEWAY_CAPABILITIES
        assert ws_server.gateway_health()["capabilities"] == list(GATEWAY_CAPABILITIES)
        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake))
        await notify(True, "listening")
        await notify(False, "listening")
        assert fake.text_frames[0]["capabilities"] == ["mute"]
        assert "capabilities" not in fake.text_frames[1], "通话外不带"

    async def test_the_protocol_table_lists_it(self):
        doc = ws_server.__doc__ or ""
        assert "``mute {muted}``" in doc


class TestGateReset:
    def test_reset_clears_the_preroll_and_closes(self):
        gate = SpeechGate(preroll_ms=60, hangover_ms=100)
        for _ in range(3):
            gate.feed(STALE, voiced=False, muted=False)
        gate.force_close()
        gate.reset()
        assert not gate.is_open
        steps = gate.feed(VOICE, voiced=True, muted=False)
        # 没有「先等一口气」，开门那一段只有这一帧——预录里的旧音频没了。
        assert [s.action.name for s in steps] == ["OPEN", "FEED"]
        assert steps[1].pcm == VOICE


class TestMuteMidSentence:
    async def test_muting_mid_sentence_drops_it_and_cancels_the_request(self, capsys):
        tl = Timeline()
        asked, responder = _asker()
        s, conn, asr = _call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _speak(conn)
        assert asr.utterance_open
        asr.push(Transcript(text="帮我删掉这个", definite=False, request=1))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(30)
        assert asr.aborted == [1] and asr.ended == [], "取消，不是收尾"
        asr.push(Transcript(text="帮我删掉这个。", definite=True, request=1))
        await asyncio.sleep(0.9 + 0.05)
        assert asked == [], "半句话不派活"
        assert "静音时这句没说完，丢弃：帮我删掉这个" in capsys.readouterr().out
        assert s.call_active, "静音不是挂断"
        conn.close()
        await run

    async def test_a_sentence_finished_before_muting_is_still_dispatched(self):
        tl = Timeline()
        asked, responder = _asker("收到。")
        s, conn, asr = _call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _speak(conn)
        await _pause(conn)
        assert asr.ended == [1]
        conn.push(Mute(muted=True))
        await _settle(30)
        asr.push(Transcript(text="跑一下测试。", definite=True, request=1))
        await _until(lambda: asked)
        assert asked == ["跑一下测试。"]
        assert asr.aborted == []
        conn.close()
        await run


class TestWhileMuted:
    async def test_audio_while_muted_opens_nothing(self):
        tl = Timeline()
        s, conn, asr = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        fed_before = len(asr.fed)
        await _speak(conn, frames=10)
        assert asr.utterances == 0 and not asr.utterance_open, "静音中不开识别请求、不花钱"
        assert len(asr.fed) == fed_before
        assert s._call_vad.is_speaking is False, "静音中的帧不喂 VAD"
        conn.close()
        await run

    async def test_no_stale_preroll_after_unmute(self):
        """静音前进了预录缓冲的音频、静音期间漏进来的帧：恢复后的第一句都不带。"""
        tl = Timeline()
        s, conn, asr = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        # 静音前：门关着，但 VAD 判不是人声的帧进了预录环（FakeCallVad 只认首字节 1）。
        stale_quiet = b"\x00\x05" * (len(QUIET) // 2)
        for _ in range(3):
            conn.push(AudioIn(stale_quiet))
        await _settle(20)
        conn.push(Mute(muted=True))
        await _settle(10)
        for _ in range(3):
            conn.push(AudioIn(STALE))  # 静音期间漏进来的
        await _settle(20)
        conn.push(Mute(muted=False))
        await _settle(10)
        await _speak(conn, frames=3)
        assert asr.utterances == 1
        fed = _fed(asr)
        assert stale_quiet not in fed, "静音前的预录不许补进恢复后的第一句"
        assert STALE not in fed, "静音期间的帧不许补进来"
        assert fed == VOICE * 3, "只有恢复之后说的"
        assert s._call_vad.resets >= 2, "静音、恢复各清一次 VAD"
        conn.close()
        await run

    async def test_a_continuation_after_unmute_carries_no_pre_mute_audio(self):
        """说完一句（定稿还在路上）→ 静音 → 恢复马上又开口：不把静音前的音频补进新请求。"""
        tl = Timeline()
        s, conn, asr = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        for _ in range(5):
            conn.push(AudioIn(STALE))
        await _settle(30)
        await _pause(conn)
        assert asr.ended == [1]
        conn.push(Mute(muted=True))
        await _settle(10)
        conn.push(Mute(muted=False))
        await _settle(10)
        mark = len(asr.fed)
        await _speak(conn, frames=3)
        assert asr.utterances == 2
        assert STALE not in b"".join(asr.fed[mark:])
        conn.close()
        await run

    async def test_holding_interrupt_while_muted_still_transmits_then_mutes_again(self):
        tl = Timeline()
        asked, responder = _asker("好。")
        s, conn, asr = _call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        conn.push(TalkInterrupt())
        await _settle(10)
        await _speak(conn, frames=4)
        assert asr.utterance_open, "按住是明确的意图：静音中照样送"
        assert _fed(asr) == VOICE * 4
        conn.push(TalkEnd())
        await _settle(30)
        assert asr.ended == [1]
        asr.push(Transcript(text="停一下。", definite=True, request=1))
        await _until(lambda: asked)
        assert asked == ["停一下。"]
        # 松手之后回到静音：再说话不开请求。
        await _speak(conn, frames=10)
        assert asr.utterances == 1
        conn.close()
        await run

    async def test_hang_up_and_new_call_reset_mute(self):
        tl = Timeline()
        s, conn, asr = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        assert s._call_muted
        conn.push(CallEnd())
        await _settle(10)
        assert not s._call_muted, "挂断回到不静音"
        conn.push(CallStart(greet=False))
        await _settle(10)
        await _speak(conn, frames=3)
        assert asr.utterances == 1, "新的一通电话不静音"
        conn.close()
        await run

    async def test_mute_outside_a_call_is_ignored(self):
        tl = Timeline()
        s, conn, _ = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(Mute(muted=True))
        await _settle(10)
        assert not s._call_muted
        conn.close()
        await run
