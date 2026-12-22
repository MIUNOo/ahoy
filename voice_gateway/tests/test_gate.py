# SPDX-License-Identifier: AGPL-3.0-only
"""持续通话的门：预录缓冲、停顿收尾（默认 1500ms，2026-12-22 前 800ms）、半双工关门。

这组测试守的也是钱：**没人说话时门必须关着**，关着就一个字节都不送。
"""

from __future__ import annotations

from voice_gateway.constants import BYTES_PER_FRAME
from voice_gateway.gate import GateAction, SpeechGate


def frame(tag: int) -> bytes:
    return bytes([tag]) * BYTES_PER_FRAME


def actions(steps):
    return [s.action for s in steps]


class TestClosedCostsNothing:
    def test_silence_never_opens_and_never_feeds(self):
        gate = SpeechGate()
        for i in range(500):  # 10 秒安静
            assert gate.feed(frame(i % 250), voiced=False, muted=False) == []
        assert not gate.is_open

    def test_muted_voice_never_opens(self):
        """agent 在说话时麦克风录到的是回声，门不许开。"""
        gate = SpeechGate()
        for _ in range(100):
            assert gate.feed(frame(1), voiced=True, muted=True) == []
        assert not gate.is_open


class TestPreroll:
    def test_opening_carries_the_last_300ms(self):
        gate = SpeechGate(preroll_ms=300, hangover_ms=800)
        for i in range(1, 31):  # 30 帧安静（600ms），只该留最后 15 帧
            gate.feed(frame(i), voiced=False, muted=False)
        steps = gate.feed(frame(99), voiced=True, muted=False)
        assert actions(steps) == [GateAction.OPEN, GateAction.FEED]
        fed = steps[1].pcm
        assert fed == b"".join(frame(i) for i in range(16, 31)) + frame(99)
        assert len(fed) == 16 * BYTES_PER_FRAME

    def test_preroll_is_short_when_speech_starts_right_away(self):
        gate = SpeechGate(preroll_ms=300)
        gate.feed(frame(1), voiced=False, muted=False)
        steps = gate.feed(frame(2), voiced=True, muted=False)
        assert steps[1].pcm == frame(1) + frame(2)

    def test_zero_preroll(self):
        gate = SpeechGate(preroll_ms=0)
        gate.feed(frame(1), voiced=False, muted=False)
        steps = gate.feed(frame(2), voiced=True, muted=False)
        assert steps[1].pcm == frame(2)


class TestHangover:
    def _open(self, **kw):
        gate = SpeechGate(**kw)
        gate.feed(frame(1), voiced=True, muted=False)
        return gate

    def test_closes_after_exactly_800ms_of_silence(self):
        gate = self._open(hangover_ms=800)
        for _ in range(39):
            steps = gate.feed(frame(0), voiced=False, muted=False)
            assert actions(steps) == [GateAction.FEED], "停顿里的静音也要送，ASR 断句要用"
        steps = gate.feed(frame(0), voiced=False, muted=False)
        assert actions(steps) == [GateAction.FEED, GateAction.CLOSE]
        assert not gate.is_open

    def test_a_short_pause_does_not_close(self):
        gate = self._open(hangover_ms=800)
        for _ in range(30):  # 600ms 换气
            gate.feed(frame(0), voiced=False, muted=False)
        gate.feed(frame(1), voiced=True, muted=False)
        for _ in range(39):
            steps = gate.feed(frame(0), voiced=False, muted=False)
        assert gate.is_open
        assert GateAction.CLOSE not in actions(steps)

    def test_default_waits_1500ms_so_a_breath_between_sentences_does_not_close(self):
        """2026-12-22：「…is flaky.（喘口气）Find out why…」中间停 1 秒多，不许当成说完。"""
        gate = self._open()
        for _ in range(60):  # 1.2 秒：以前的 800ms 早关了
            gate.feed(frame(0), voiced=False, muted=False)
        assert gate.is_open
        gate.feed(frame(1), voiced=True, muted=False)
        for _ in range(74):
            steps = gate.feed(frame(0), voiced=False, muted=False)
            assert actions(steps) == [GateAction.FEED]
        steps = gate.feed(frame(0), voiced=False, muted=False)
        assert actions(steps) == [GateAction.FEED, GateAction.CLOSE], "连着 1500ms 没人声才关"

    def test_reopens_for_the_next_sentence(self):
        gate = self._open(hangover_ms=100)
        for _ in range(5):
            gate.feed(frame(0), voiced=False, muted=False)
        assert not gate.is_open
        steps = gate.feed(frame(2), voiced=True, muted=False)
        assert actions(steps)[0] is GateAction.OPEN


class TestHalfDuplex:
    def test_agent_starting_to_speak_closes_an_open_gate(self):
        gate = SpeechGate()
        gate.feed(frame(1), voiced=True, muted=False)
        steps = gate.feed(frame(1), voiced=True, muted=True)
        assert actions(steps) == [GateAction.CLOSE]
        assert not gate.is_open

    def test_speech_right_after_unmute_opens_at_once(self):
        """2026-09-30 推翻「闭嘴解除后先等一帧安静」：真机上用户在回声保护期一过
        就接着说「删掉这个 test 文件」，「删掉」两个字被那条规则整段扔了，ASR 只
        听到「这个 test 文件。」。解除时刻（手机播完 + 保护期）本身就是回声防线，
        解除之后的人声当场开门。"""
        gate = SpeechGate()
        for _ in range(10):
            gate.feed(frame(5), voiced=True, muted=True)
        steps = gate.feed(frame(6), voiced=True, muted=False)
        assert actions(steps) == [GateAction.OPEN, GateAction.FEED]
        assert steps[1].pcm == frame(6), "闭嘴期间的帧（回声）一帧都不进预录"

    def test_first_words_after_unmute_are_all_kept(self):
        """交互序列：agent 念完 → 保护期 → 安静两帧 → 用户开口「删掉」→ 换口气 →
        「这个 test 文件」。门在「删掉」第一帧就开，整句一个字不丢。"""
        gate = SpeechGate(preroll_ms=300, hangover_ms=800)
        for _ in range(50):
            gate.feed(frame(9), voiced=True, muted=True)  # 念着 + 回声保护期
        gate.feed(frame(0), voiced=False, muted=False)
        gate.feed(frame(0), voiced=False, muted=False)
        sent = b""
        opened_at = None
        words = [(frame(1), True)] * 20 + [(frame(0), False)] * 6 + [(frame(2), True)] * 40
        for i, (pcm, voiced) in enumerate(words):
            for step in gate.feed(pcm, voiced=voiced, muted=False):
                if step.action is GateAction.OPEN and opened_at is None:
                    opened_at = i
                if step.action is GateAction.FEED:
                    sent += step.pcm
        assert opened_at == 0, "「删掉」第一帧就开门"
        assert sent.count(frame(1)) == 20, "「删掉」一帧不丢"
        assert sent.count(frame(2)) == 40
        assert frame(9) not in sent

    def test_explicit_force_close_still_waits_for_a_breath(self):
        """超时强制收尾（一直有人声，比如电视）之后仍然要先安静一下才重开——
        但这段人声留进预录，下一句开头不丢。"""
        gate = SpeechGate(preroll_ms=100)
        gate.feed(frame(1), voiced=True, muted=False)
        gate.force_close()
        assert gate.feed(frame(3), voiced=True, muted=False) == []
        gate.feed(frame(0), voiced=False, muted=False)
        steps = gate.feed(frame(4), voiced=True, muted=False)
        assert actions(steps)[0] is GateAction.OPEN
        assert frame(3) in steps[1].pcm

    def test_muted_audio_does_not_leak_into_preroll(self):
        gate = SpeechGate(preroll_ms=300)
        for _ in range(20):
            gate.feed(frame(5), voiced=False, muted=True)  # 回声，被闭嘴挡着
        gate.feed(frame(0), voiced=False, muted=False)
        steps = gate.feed(frame(7), voiced=True, muted=False)
        assert frame(5) not in steps[1].pcm
        assert steps[1].pcm == frame(0) + frame(7)

    def test_force_close_when_closed_is_a_no_op(self):
        assert SpeechGate().force_close() == []


class TestVoiceGateRule:
    """持续通话里门许不许开的规则表（2026-09-28 用户拍板）。"""

    def test_idle_opens(self):
        from voice_gateway.gate import voice_gate_open

        assert voice_gate_open("idle", speaking=False) is True
        assert voice_gate_open(None, speaking=False) is True, "不知道的当空闲"

    def test_running_closes(self):
        from voice_gateway.gate import voice_gate_open

        assert voice_gate_open("running", speaking=False) is False

    def test_waiting_for_you_closes(self):
        """2026-09-28 晚推翻了「等你时门打开」：决定只认按键和屏幕按钮。"""
        from voice_gateway.gate import voice_gate_open

        assert voice_gate_open("waiting", speaking=False) is False

    def test_agent_speaking_closes_whatever_the_state(self):
        from voice_gateway.gate import voice_gate_open

        for state in ("idle", "running", "waiting", None):
            assert voice_gate_open(state, speaking=True) is False


class TestConfiguredHangover:
    def test_default_is_1500ms(self):
        import inspect

        from voice_gateway.config import Settings
        from voice_gateway.session import CallSession

        assert Settings(_env_file=None).call_hangover_ms == 1500
        assert inspect.signature(CallSession.__init__).parameters["call_hangover_ms"].default == 1500
        assert SpeechGate().hangover_frames == 75

    def test_env_var_still_overrides(self, monkeypatch):
        from voice_gateway.config import Settings

        monkeypatch.setenv("CALL_HANGOVER_MS", "800")
        assert Settings(_env_file=None).call_hangover_ms == 800
