# SPDX-License-Identifier: AGPL-3.0-only
"""持续通话里的临时静音（2026-10-13，``mute {muted}`` 帧）。

用户拍板的规则：

- 静音期间 App 不送麦克风音频（零 ASR 花费）；网关万一还收到帧，一律扔掉、不喂 VAD；
- 静音那一刻门还开着 = 这句没说完：走挂断时的丢弃路，不派、不等定稿、ASR 请求取消；
- 门和 VAD 回到干净状态、预录缓冲清空：恢复之后的第一句不许带上静音之前的音频；
- **只在静音那一刻清，取消静音时不再清第二遍**（2026-10-15）：取消静音后紧跟着的
  第一帧直接进 VAD 和预录环，第一个字不被吃掉；备用 ASR 连接照样握着；
- **静音时按住打断不认**（2026-10-15，推翻 10-13 的「静音时按住照送」）：App 上按不动；
  静音那一刻还按着的，这一句丢掉（同「半句丢掉」）；
- 5 秒上行体检认静音：静音中不判、不报警，取消静音后从那一刻起重新数；
- 挂断、新的一通电话都回到不静音；
- 网关在 ``call_state.capabilities`` / ``status.capabilities`` 里报 ``mute``。
"""

from __future__ import annotations

import asyncio
import json

from structlog.testing import capture_logs
from test_hangup_redial import _asker, _call, _pause, _speak
from test_session_call import QUIET, VOICE, _settle
from test_stale_report import Timeline, _until
from test_ws_server import FakeServerConn, _drain

from voice_gateway import session as session_mod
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
        assert fake.text_frames[0]["capabilities"] == ["mute", "client_asr", "client_tts", "images", "lang_en", "projects", "push_v1"]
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

    async def test_vad_is_reset_at_mute_only_not_again_at_unmute(self):
        tl = Timeline()
        s, conn, asr = _call(tl)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        before = s._call_vad.resets
        conn.push(Mute(muted=True))
        await _settle(10)
        assert s._call_vad.resets == before + 1, "静音那一刻清一次"
        conn.push(Mute(muted=False))
        await _settle(10)
        assert s._call_vad.resets == before + 1, "取消静音不再清（静音期间什么都没喂进去）"
        conn.close()
        await run

    async def test_interrupt_is_ignored_while_muted(self):
        """静音时 App 上按住打断按不动；老 App 真发来了也不认，更不报「没收到声音」。"""
        tl = Timeline()
        notices: list[str] = []

        async def on_notice(message):
            notices.append(message)

        interrupts: list[int] = []

        async def on_interrupt():
            interrupts.append(1)

        s, conn, asr = _call(tl, on_notice=on_notice, on_interrupt=on_interrupt)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        conn.push(TalkInterrupt())
        await _settle(10)
        await _speak(conn, frames=4)
        conn.push(TalkEnd())
        await _settle(30)
        assert not s._call_ptt
        assert asr.utterances == 0 and asr.fed == [], "静音中一帧都不送 ASR"
        assert interrupts == [], "不认就是不认：任务也不停"
        assert notices == [], "不开空句子、不报「没收到手机的声音」"
        conn.close()
        await run

    async def test_muting_while_holding_interrupt_drops_that_sentence(self):
        """系统通话界面上的静音键按下时还按着按住打断：这一句没说完，丢（同半句丢弃）。"""
        tl = Timeline()
        asked, responder = _asker("好。")
        s, conn, asr = _call(tl, responder=responder)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(TalkInterrupt())
        await _settle(10)
        await _speak(conn, frames=4)
        assert asr.utterance_open
        conn.push(Mute(muted=True))
        await _settle(30)
        assert not s._call_ptt
        assert asr.aborted == [1] and asr.ended == [], "取消，不是收尾"
        asr.push(Transcript(text="停一下。", definite=True, request=1))
        await asyncio.sleep(0.9 + 0.05)
        assert asked == [], "没说完的不派"
        # App 随后补发的强制松手帧：已经松过了，忽略。
        conn.push(TalkEnd(discard=True))
        await _settle(10)
        await _speak(conn, frames=10)
        assert asr.utterances == 1, "静音中再说话不开请求"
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


class TestFirstWordAfterUnmute:
    """取消静音后马上开口：第一个字要进这一句（2026-10-15，「跟微信电话一样快」）。"""

    async def test_first_frames_after_unmute_are_in_the_utterance(self):
        tl = Timeline()
        s, conn, asr = _call(tl)
        s._call_vad_factory = LaggyVad
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await _settle(10)
        conn.push(Mute(muted=False))
        # 不等任何东西，紧跟着就是人声：前几帧 VAD 还没认出来（真 VAD 要攒几帧），
        # 靠预录环补回来。
        onset = [b"\x01" + bytes([n]) * (len(VOICE) - 1) for n in range(2, 8)]
        for pcm in onset:
            conn.push(AudioIn(pcm))
        await _settle(40)
        assert asr.utterances == 1
        fed = _fed(asr)
        assert fed.startswith(onset[0]), "取消静音后的第一帧就是这一句的开头，没被重置吃掉"
        assert fed == b"".join(onset)
        conn.close()
        await run

    async def test_unmute_keeps_the_spare_asr_connection_warm(self):
        tl = Timeline()
        s, conn, asr = _call(tl)
        warmed: list[str] = []
        asr.prewarm = warmed.append
        asr.keep_warm = False
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        assert asr.keep_warm is True, "通话里备用连接一直握着"
        conn.push(Mute(muted=True))
        await _settle(10)
        assert asr.keep_warm is True, "静音不收备用连接（取消静音就要用）"
        warmed.clear()
        conn.push(Mute(muted=False))
        await _settle(10)
        assert warmed == ["取消静音"], "取消静音时补握一条（被扔掉 / 被用掉了也不用现握）"
        conn.close()
        await run


class TestUplinkCheckWhileMuted:
    """5 秒上行体检认静音：静音中不判、不报警；取消静音后从那一刻起重新数。"""

    @staticmethod
    def _notices():
        notices: list[str] = []

        async def on_notice(message):
            notices.append(message)

        return notices, on_notice

    async def test_muted_zero_frames_are_not_an_alarm(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.05)
        notices, on_notice = self._notices()
        tl = Timeline()
        s, conn, asr = _call(tl, on_notice=on_notice)
        with capture_logs() as logs:
            run = asyncio.create_task(s.run())
            conn.push(CallStart(greet=False))
            # 开头几帧全 0（兜底采集刚起来），然后静音（iOS 把输入压成全 0，App 也不送了）。
            for _ in range(5):
                conn.push(AudioIn(QUIET))
            await _settle(10)
            conn.push(Mute(muted=True))
            await asyncio.sleep(0.12)
            conn.close()
            await run
        assert notices == [], "静音时的全 0 / 没帧不是故障"
        assert any(e["event"].startswith("持续通话上行体检：静音中") for e in logs)

    async def test_check_reruns_after_unmute_and_passes_on_real_audio(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.05)
        notices, on_notice = self._notices()
        tl = Timeline()
        s, conn, asr = _call(tl, on_notice=on_notice)
        with capture_logs() as logs:
            run = asyncio.create_task(s.run())
            conn.push(CallStart(greet=False))
            for _ in range(5):
                conn.push(AudioIn(QUIET))
            await _settle(10)
            conn.push(Mute(muted=True))
            await asyncio.sleep(0.08)
            conn.push(Mute(muted=False))
            await _speak(conn, frames=3)
            await asyncio.sleep(0.1)
            conn.close()
            await run
        assert notices == []
        checks = [e for e in logs if e["event"] == "持续通话上行体检"]
        assert checks and checks[0]["判断"] != "收到了音频但全是数字静音——App 的采集在送填充的空帧"

    async def test_real_silence_after_unmute_is_still_called_out(self, monkeypatch):
        monkeypatch.setattr(session_mod, "CALL_UPLINK_CHECK_SECONDS", 0.05)
        notices, on_notice = self._notices()
        tl = Timeline()
        s, conn, asr = _call(tl, on_notice=on_notice)
        run = asyncio.create_task(s.run())
        conn.push(CallStart(greet=False))
        await _settle(10)
        conn.push(Mute(muted=True))
        await asyncio.sleep(0.08)
        conn.push(Mute(muted=False))
        for _ in range(10):
            conn.push(AudioIn(QUIET))
        await asyncio.sleep(0.1)
        conn.close()
        await run
        assert notices == [session_mod.CALL_UPLINK_SILENT_NOTICE], "取消静音后还是全 0：真坏了，照报"


class LaggyVad:
    """像真 VAD 一样要攒几帧才认出人声（这里是 2 帧），只在 feed 时更新。"""

    LAG = 2

    def __init__(self) -> None:
        self.is_speaking = False
        self.resets = 0
        self._run = 0

    def feed(self, pcm):
        self._run = self._run + 1 if pcm[:1] == b"\x01" else 0
        self.is_speaking = self._run >= self.LAG
        return iter(())

    def reset(self):
        self.resets += 1
        self._run = 0
        self.is_speaking = False
