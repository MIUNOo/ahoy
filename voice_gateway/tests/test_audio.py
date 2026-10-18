# SPDX-License-Identifier: AGPL-3.0-only
"""音频读写与播放节奏控制测试。"""

from __future__ import annotations

import asyncio
import time
import wave

import pytest

from voice_gateway.audio import (
    AudioFormatError,
    PlaybackResult,
    Player,
    pcm_duration_seconds,
    read_wav_pcm,
    silence_pcm,
    write_wav,
)
from voice_gateway.constants import BYTES_PER_FRAME, SAMPLE_RATE


class CollectingSink:
    """记录收到的每一帧，并可在第 n 帧时触发回调（用来模拟用户插话）。"""

    def __init__(self, on_frame=None) -> None:
        self.frames: list[bytes] = []
        self._on_frame = on_frame

    async def send_frame(self, pcm_frame: bytes) -> None:
        self.frames.append(pcm_frame)
        if self._on_frame:
            self._on_frame(len(self.frames))


def _write_wav_raw(path, pcm, *, channels=1, width=2, rate=SAMPLE_RATE):
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(rate)
        wav.writeframes(pcm)


class TestWavIO:
    def test_round_trip(self, tmp_path):
        pcm = bytes(range(256)) * 4
        path = tmp_path / "a.wav"
        write_wav(path, pcm)
        assert read_wav_pcm(path) == pcm

    def test_creates_parent_directory(self, tmp_path):
        path = tmp_path / "deep" / "nested" / "a.wav"
        write_wav(path, b"\x00" * 320)
        assert path.exists()

    def test_rejects_wrong_sample_rate(self, tmp_path):
        path = tmp_path / "wrong.wav"
        _write_wav_raw(path, b"\x00" * 320, rate=16000)
        with pytest.raises(AudioFormatError, match="16000Hz"):
            read_wav_pcm(path)

    def test_rejects_stereo(self, tmp_path):
        path = tmp_path / "stereo.wav"
        _write_wav_raw(path, b"\x00" * 640, channels=2)
        with pytest.raises(AudioFormatError, match="2ch"):
            read_wav_pcm(path)

    def test_rejects_8bit(self, tmp_path):
        path = tmp_path / "eight.wav"
        _write_wav_raw(path, b"\x00" * 320, width=1)
        with pytest.raises(AudioFormatError, match="8bit"):
            read_wav_pcm(path)

    def test_duration(self):
        one_second = b"\x00" * (SAMPLE_RATE * 2)
        assert pcm_duration_seconds(one_second) == pytest.approx(1.0)
        assert pcm_duration_seconds(b"") == 0.0


class TestSilence:
    def test_duration_matches_request(self):
        assert pcm_duration_seconds(silence_pcm(1.0)) == pytest.approx(1.0)
        assert pcm_duration_seconds(silence_pcm(5.0)) == pytest.approx(5.0)

    def test_is_actually_silent(self):
        assert set(silence_pcm(0.1)) == {0}

    def test_aligns_to_whole_frames(self):
        # 半帧长度的音频会让节奏控制的粒度错位，必须补齐到整帧
        assert len(silence_pcm(0.105)) % BYTES_PER_FRAME == 0

    def test_zero_and_negative_yield_nothing(self):
        assert silence_pcm(0) == b""
        assert silence_pcm(-1) == b""

    def test_tiny_duration_still_yields_one_frame(self):
        assert len(silence_pcm(0.001)) == BYTES_PER_FRAME


class TestPlayer:
    async def test_sends_every_frame(self):
        sink = CollectingSink()
        player = Player(sink, frame_ms=1)
        pcm = b"\x11" * (BYTES_PER_FRAME * 5)

        assert await player.play(pcm) is PlaybackResult.COMPLETED
        assert len(sink.frames) == 5
        assert all(len(f) == BYTES_PER_FRAME for f in sink.frames)

    async def test_pads_short_final_frame(self):
        sink = CollectingSink()
        player = Player(sink, frame_ms=1)
        await player.play(b"\x11" * (BYTES_PER_FRAME + 10))

        assert len(sink.frames) == 2
        assert sink.frames[1] == b"\x11" * 10 + b"\x00" * (BYTES_PER_FRAME - 10)

    async def test_empty_pcm_is_a_noop(self):
        sink = CollectingSink()
        player = Player(sink, frame_ms=1)
        assert await player.play(b"") is PlaybackResult.COMPLETED
        assert sink.frames == []

    async def test_interrupt_stops_playback_early(self):
        """核心行为：用户一开口，剩下的音频必须立刻作废。"""
        player: Player | None = None

        def on_frame(count: int) -> None:
            if count == 3 and player is not None:
                player.interrupt()

        sink = CollectingSink(on_frame)
        player = Player(sink, frame_ms=1)
        result = await player.play(b"\x11" * (BYTES_PER_FRAME * 100))

        assert result is PlaybackResult.INTERRUPTED
        # 已经推出去的帧不可撤回，但绝不该把 100 帧全发完
        assert 3 <= len(sink.frames) <= 5

    async def test_interrupt_before_play_does_not_leak(self):
        """未在播放时调 interrupt 不应影响下一次播放。"""
        sink = CollectingSink()
        player = Player(sink, frame_ms=1)
        player.interrupt()

        assert await player.play(b"\x11" * (BYTES_PER_FRAME * 3)) is PlaybackResult.COMPLETED
        assert len(sink.frames) == 3

    async def test_can_replay_after_interruption(self):
        player: Player | None = None

        def on_frame(count: int) -> None:
            if count == 2 and player is not None:
                player.interrupt()

        sink = CollectingSink(on_frame)
        player = Player(sink, frame_ms=1)
        await player.play(b"\x11" * (BYTES_PER_FRAME * 50))
        first_round = len(sink.frames)

        sink._on_frame = None
        assert await player.play(b"\x22" * (BYTES_PER_FRAME * 3)) is PlaybackResult.COMPLETED
        assert len(sink.frames) == first_round + 3

    async def test_is_playing_reflects_state(self):
        sink = CollectingSink()
        player = Player(sink, frame_ms=5)
        assert player.is_playing is False

        task = asyncio.create_task(player.play(b"\x11" * (BYTES_PER_FRAME * 10)))
        await asyncio.sleep(0.01)
        assert player.is_playing is True

        player.interrupt()
        await task
        assert player.is_playing is False

    async def test_paces_in_real_time(self):
        """不限速地灌音频会让打断失效，所以节奏控制必须真的在等。"""
        sink = CollectingSink()
        player = Player(sink, frame_ms=10)

        started = time.monotonic()
        await player.play(b"\x11" * (BYTES_PER_FRAME * 5))
        elapsed = time.monotonic() - started

        # 5 帧 x 10ms = 50ms，放宽下界以容忍调度抖动
        assert elapsed >= 0.03
        assert len(sink.frames) == 5
