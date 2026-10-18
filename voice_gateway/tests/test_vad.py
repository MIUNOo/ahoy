# SPDX-License-Identifier: AGPL-3.0-only
"""VAD 状态机测试。

只测状态机（迟滞、连续窗口、静音挂起），不测模型本身 —— 模型的表现是用真实
电话录音验证的，见 scripts/check_vad.py。这里覆盖的是靠喂音频试不出来的边界。
"""

from __future__ import annotations

import pytest

from voice_gateway.vad import VadEvent, VoiceActivityDetector


class FakeDetector(VoiceActivityDetector):
    """跳过 ONNX 加载，只保留状态机。"""

    def __init__(self, **kwargs):
        params = {
            "sample_rate": 8000,
            "start_threshold": 0.3,
            "end_threshold": 0.2,
            "start_windows": 2,
            "min_silence_ms": 600,
            "min_speech_ms": 120,
        }
        params.update(kwargs)

        self.sample_rate = params["sample_rate"]
        self.window = 256
        self.window_ms = 32
        self.start_threshold = params["start_threshold"]
        self.end_threshold = params["end_threshold"]
        self.start_windows = max(1, params["start_windows"])
        self.min_silence_windows = max(1, params["min_silence_ms"] // self.window_ms)
        self.min_speech_windows = max(1, params["min_speech_ms"] // self.window_ms)

        self._buffer = bytearray()
        self._elapsed_ms = 0
        self._in_speech = False
        self._speech_windows = 0
        self._silence_windows = 0
        self._last_probability = 0.0

    def run(self, probabilities):
        events = []
        for probability in probabilities:
            events.extend(self.advance(probability))
        return events


def _kinds(events):
    return [e.event for e in events]


class TestSpeechStart:
    def test_single_window_over_threshold_does_not_trigger(self):
        """底噪偶尔冒到 0.3 以上，单窗口就触发会让 AI 频繁自我打断。"""
        detector = FakeDetector()
        assert detector.run([0.5]) == []
        assert not detector.is_speaking

    def test_two_consecutive_windows_trigger(self):
        detector = FakeDetector()
        events = detector.run([0.5, 0.5])
        assert _kinds(events) == [VadEvent.SPEECH_START]
        assert detector.is_speaking

    def test_non_consecutive_windows_do_not_trigger(self):
        detector = FakeDetector()
        assert detector.run([0.5, 0.1, 0.5, 0.1]) == []

    def test_counter_resets_after_a_gap(self):
        detector = FakeDetector()
        detector.run([0.5, 0.1])
        assert detector.run([0.5]) == []  # 重新计数，还差一个
        assert _kinds(detector.run([0.5])) == [VadEvent.SPEECH_START]

    def test_below_threshold_never_triggers(self):
        detector = FakeDetector()
        assert detector.run([0.29] * 20) == []

    def test_start_windows_is_configurable(self):
        detector = FakeDetector(start_windows=1)
        assert _kinds(detector.run([0.5])) == [VadEvent.SPEECH_START]

    def test_start_event_carries_probability_and_time(self):
        detector = FakeDetector()
        events = detector.run([0.5, 0.75])
        assert events[0].probability == 0.75
        assert events[0].at_ms == 64  # 两个 32ms 窗口


class TestSpeechEnd:
    def _start(self, detector):
        detector.run([0.9, 0.9])

    def test_requires_sustained_silence(self):
        """一句话中间的换气不能被当成说完。"""
        detector = FakeDetector(min_silence_ms=600)  # 约 18 个窗口
        self._start(detector)
        detector.run([0.9] * 5)
        assert detector.run([0.05] * 10) == []  # 静音还不够长
        assert detector.is_speaking

    def test_ends_after_enough_silence(self):
        detector = FakeDetector(min_silence_ms=600)
        self._start(detector)
        detector.run([0.9] * 5)
        events = detector.run([0.05] * 20)
        assert _kinds(events) == [VadEvent.SPEECH_END]
        assert not detector.is_speaking

    def test_hysteresis_keeps_speech_alive_between_thresholds(self):
        """概率落在 end 与 start 之间时仍算说话中，避免抖动。"""
        detector = FakeDetector(start_threshold=0.3, end_threshold=0.2)
        self._start(detector)
        assert detector.run([0.25] * 30) == []
        assert detector.is_speaking

    def test_silence_counter_resets_on_speech(self):
        detector = FakeDetector(min_silence_ms=600)
        self._start(detector)
        detector.run([0.9] * 5)
        detector.run([0.05] * 10)   # 静音累积
        detector.run([0.9])         # 又说话了，计数清零
        assert detector.run([0.05] * 10) == []
        assert detector.is_speaking

    def test_too_short_speech_is_discarded(self):
        """短促杂音不该被当成一次有效发言。"""
        detector = FakeDetector(min_speech_ms=200, start_windows=1)
        detector.run([0.9])              # 起始，speech_windows=1
        events = detector.run([0.05] * 25)
        assert events == []              # 时长不够，不报 SPEECH_END
        assert not detector.is_speaking  # 但状态确实退出了

    def test_long_enough_speech_is_reported(self):
        detector = FakeDetector(min_speech_ms=100, start_windows=1)
        detector.run([0.9] * 5)
        events = detector.run([0.05] * 25)
        assert _kinds(events) == [VadEvent.SPEECH_END]


class TestFullCycles:
    def test_two_utterances_produce_two_pairs(self):
        detector = FakeDetector()
        events = detector.run(
            [0.9] * 10 + [0.05] * 25 + [0.9] * 10 + [0.05] * 25
        )
        assert _kinds(events) == [
            VadEvent.SPEECH_START,
            VadEvent.SPEECH_END,
            VadEvent.SPEECH_START,
            VadEvent.SPEECH_END,
        ]

    def test_elapsed_time_advances_monotonically(self):
        detector = FakeDetector()
        events = detector.run([0.9] * 10 + [0.05] * 25 + [0.9] * 10 + [0.05] * 25)
        times = [e.at_ms for e in events]
        assert times == sorted(times)

    def test_reset_clears_state(self):
        detector = FakeDetector()
        detector.run([0.9] * 10)
        assert detector.is_speaking
        detector._buffer.clear()
        detector.__init__()
        assert not detector.is_speaking
        assert detector.last_probability == 0.0


class TestConstruction:
    def test_rejects_unsupported_sample_rate(self):
        with pytest.raises(ValueError, match="不支持的采样率"):
            VoiceActivityDetector(sample_rate=44100)

    def test_window_matches_telephony_rate(self):
        detector = FakeDetector()
        assert detector.window == 256
        assert detector.window_ms == 32


class TestInputLevel:
    """喂 VAD 之前的自动增益（2026-10-03）：真机人声只有 -30 dBFS 上下，silero 8k 在
    这个音量上认得又晚又断续。只改 VAD 的输入，送 ASR 的音频不动。"""

    @staticmethod
    def _frame(amplitude: int) -> bytes:
        import numpy as np

        samples = np.full(160, amplitude, dtype=np.int16)
        samples[::2] *= -1
        return samples.tobytes()

    @staticmethod
    def _peak(pcm: bytes) -> int:
        import numpy as np

        return int(np.abs(np.frombuffer(pcm, dtype=np.int16).astype(np.int32)).max())

    def test_quiet_speech_is_brought_up_to_the_target(self):
        from voice_gateway.vad import AGC_TARGET_PEAK, InputLevel

        level = InputLevel(max_gain=10)
        out = level.apply(self._frame(1000))  # ≈ -30 dBFS
        assert abs(self._peak(out) - AGC_TARGET_PEAK) <= 2

    def test_gain_is_capped(self):
        from voice_gateway.vad import InputLevel

        level = InputLevel(max_gain=10)
        out = level.apply(self._frame(50))  # 底噪：最多放大 10 倍
        assert self._peak(out) == 500

    def test_loud_speech_is_turned_down_not_clipped(self):
        from voice_gateway.vad import AGC_TARGET_PEAK, InputLevel

        level = InputLevel(max_gain=10)
        out = level.apply(self._frame(20000))
        assert self._peak(out) <= AGC_TARGET_PEAK + 2

    def test_gain_recovers_slowly_after_a_loud_word(self):
        from voice_gateway.vad import InputLevel

        level = InputLevel(max_gain=10)
        level.apply(self._frame(20000))
        loud_gain = level.gain
        level.apply(self._frame(1000))
        assert level.gain < 1.0, "紧跟着的轻音节不该被一下放大十倍"
        assert level.gain >= loud_gain
        level.reset()
        assert level.gain == 10

    def test_detector_feeds_the_model_the_levelled_audio(self):
        from voice_gateway.vad import InputLevel

        detector = FakeDetector()
        detector._level = InputLevel(max_gain=10)
        seen: list[bytes] = []
        detector._process_window = lambda chunk: (seen.append(chunk), iter(()))[1]
        list(detector.feed(self._frame(1000) * 2))
        assert seen and self._peak(seen[0]) > 1000
