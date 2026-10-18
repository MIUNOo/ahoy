# SPDX-License-Identifier: AGPL-3.0-only
"""音频读写与播放节奏控制。

AudioSocket 没有流控：写多快它就收多快，一次性灌进去几秒钟的音频，Asterisk
只会把它缓冲住照直播完。那样一来用户中途插话时，已经排队的音频还会继续响，
打断就成了摆设。

所以播放必须按真实时间逐帧推送（20ms 一帧），并且随时可中止 —— 这是
barge-in 能做干净的前提，也是本模块存在的唯一理由。
"""

from __future__ import annotations

import asyncio
import time
import wave
from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import Enum, auto
from pathlib import Path
from typing import Protocol

import structlog

from .constants import BYTES_PER_FRAME, FRAME_MS, SAMPLE_RATE, SAMPLE_WIDTH

log = structlog.get_logger(__name__)


class AudioFormatError(Exception):
    """音频文件不是电话链路要求的格式。"""


class FrameSink(Protocol):
    """能逐帧接收音频的对象，Transport 的各实现均满足此协议。"""

    async def send_frame(self, pcm_frame: bytes) -> None: ...


# 流式播放时节拍器最多落后多少秒还去追（见 :attr:`_Pacer.max_lag`）。五帧：
# 事件循环偶尔卡一下的那点抖动照追，上游断流的几秒不追。
STREAM_MAX_LAG_SECONDS = 0.1


class PlaybackResult(Enum):
    COMPLETED = auto()
    INTERRUPTED = auto()


def read_wav_pcm(path: Path | str) -> bytes:
    """读取 WAV 并返回裸 PCM，格式不符直接报错而不是静默重采样。

    静默转换会把「素材做错了」这类问题藏到运行时才暴露，宁可在加载时就炸。
    """
    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        if (channels, width, rate) != (1, SAMPLE_WIDTH, SAMPLE_RATE):
            raise AudioFormatError(
                f"{path} 是 {channels}ch/{width * 8}bit/{rate}Hz，"
                f"电话链路要求 1ch/{SAMPLE_WIDTH * 8}bit/{SAMPLE_RATE}Hz"
            )
        return wav.readframes(wav.getnframes())


def write_wav(path: Path | str, pcm: bytes) -> None:
    """把裸 PCM 存成 WAV，便于用普通播放器复核录到的声音。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)


def pcm_duration_seconds(pcm: bytes) -> float:
    return len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH)


def silence_pcm(seconds: float) -> bytes:
    """生成指定时长的静音。

    接通瞬间 RTP 会话和编解码都还没稳定，此时推出去的头几百毫秒会被吃掉。
    先推一段静音把通路喂热，比单纯 sleep 有效——干等的话通路依旧是冷的，
    等待结束后的第一帧照样会丢。
    """
    if seconds <= 0:
        return b""
    frames = max(1, round(seconds * 1000 / FRAME_MS))
    return b"\x00" * (frames * BYTES_PER_FRAME)


@dataclass(slots=True)
class _Pacer:
    """按固定间隔推进的节拍器，用绝对时刻推进以避免累积漂移。"""

    interval: float
    # 最多落后多少秒还去「追」。``None`` = 不设上限（整段 pcm 早就在手里的
    # :meth:`Player.play` 用：落后是事件循环被占住了，追回来就对了）。
    #
    # 流式播放（:meth:`Player.play_stream`）必须设：落后的原因往往是**上游没给
    # 音频**（TTS 首包慢、句间卡顿），这时候「追」等于把攒下的几秒一口气灌给
    # App——网关以为念完了，手机还要再播好几秒（2026-09-29 真机：首包等了 10.6
    # 秒，12 秒的汇报 1.5 秒就「发完」了，门随即打开，录进了 agent 自己念的
    # 「汇报完毕」）。
    max_lag: float | None = None
    _next: float = 0.0

    def start(self) -> None:
        self._next = time.monotonic()

    async def wait(self) -> None:
        self._next += self.interval
        now = time.monotonic()
        delay = self._next - now
        if delay > 0:
            await asyncio.sleep(delay)
        elif self.max_lag is not None and -delay > self.max_lag:
            # 落后太多：不追，从此刻重新按实时走。
            self._next = now
        # 其余 delay <= 0 表示我们稍微落后于实时（事件循环被别的任务占住了），
        # 此时不补睡，直接发下一帧把进度追回来。


class Player:
    """向一路通话按实时节奏推送音频，可随时中止。"""

    def __init__(self, sink: FrameSink, *, frame_ms: int = FRAME_MS) -> None:
        self._sink = sink
        self._frame_ms = frame_ms
        self._interrupt = asyncio.Event()
        self._playing = False
        # 上一次播放真的往 sink 推了多少帧。
        #
        # **为什么要数**：M7 真机上反复出现「文字出来了、声音没有」，而
        # 「服务端根本没合成」和「合成了但 App 没播」在两边日志上长得一模一样。
        # 服务端这头数发出去的帧、App 那头数收到的字节（`PlaybackTally`），
        # 两个数一对，病因当场就分出来了：都是 0 → TTS 没出声；这边有那边没有
        # → 掉在网络/播放引擎上。
        self.frames_sent = 0
        # 对端（App 的播放队列）按我们推过去的音频估出来的「播到哪一刻为止」
        # （2026-09-29）。对端收到一帧就排在队尾：每推一帧，队尾往后挪一帧的
        # 时长，但不会早于此刻。推得比实时快多少，对端就多缓冲多少——半双工
        # 的门要关到**这一刻**，而不是关到我们推完最后一帧。
        self.playout_ends_at = 0.0

    @property
    def is_playing(self) -> bool:
        return self._playing

    def playout_remaining(self) -> float:
        """对端估计还要播多少秒（推完了但还在对端缓冲里的那一截）。"""
        return max(0.0, self.playout_ends_at - time.monotonic())

    def drop_playout(self) -> None:
        """对端把缓冲清掉了（按住打断、``say_abort``）：估计也清零。"""
        self.playout_ends_at = min(self.playout_ends_at, time.monotonic())

    def _note_sent(self) -> None:
        self.frames_sent += 1
        self.playout_ends_at = (
            max(self.playout_ends_at, time.monotonic()) + self._frame_ms / 1000
        )

    def interrupt(self) -> None:
        """中止当前播放。用户一开口就调它，尚未推送的音频立刻作废。

        调用方都是「对端也会把缓冲清掉」的场合（按住说话 / 按住打断时 App
        先清自己的队列，撤回时紧跟一帧 ``say_abort``），所以估计的对端播放
        进度也一并清掉。
        """
        self.drop_playout()
        if self._playing:
            self._interrupt.set()

    async def play_stream(self, chunks: AsyncIterator[bytes]) -> PlaybackResult:
        """边接收边播放。

        TTS 是流式返回的，攒齐再播会白白多等一整句的合成时间（三秒的句子约
        一秒）。这里拿到一帧就播一帧，同样保持可打断。
        """
        self._interrupt.clear()
        self._playing = True
        self.frames_sent = 0
        # 节拍器**等第一帧到了才起**（2026-09-29）：以前在等 TTS 首包之前就起了，
        # 首包等了几秒，节拍器就落后几秒，第一帧一到便把这几秒一口气「追」出去。
        pacer = _Pacer(interval=self._frame_ms / 1000, max_lag=STREAM_MAX_LAG_SECONDS)
        started = False
        buffer = bytearray()
        try:
            async for chunk in chunks:
                buffer.extend(chunk)
                while len(buffer) >= BYTES_PER_FRAME:
                    if self._interrupt.is_set():
                        return PlaybackResult.INTERRUPTED
                    frame = bytes(buffer[:BYTES_PER_FRAME])
                    del buffer[:BYTES_PER_FRAME]
                    if not started:
                        pacer.start()
                        started = True
                    await self._sink.send_frame(frame)
                    self._note_sent()
                    await pacer.wait()

            if buffer and not self._interrupt.is_set():
                await self._sink.send_frame(
                    bytes(buffer) + b"\x00" * (BYTES_PER_FRAME - len(buffer))
                )
                self._note_sent()
            return (
                PlaybackResult.INTERRUPTED
                if self._interrupt.is_set()
                else PlaybackResult.COMPLETED
            )
        finally:
            self._playing = False
            self._interrupt.clear()

    async def play(self, pcm: bytes) -> PlaybackResult:
        """逐帧播完 pcm。被 interrupt() 打断则提前返回 INTERRUPTED。"""
        if not pcm:
            return PlaybackResult.COMPLETED

        self._interrupt.clear()
        self._playing = True
        self.frames_sent = 0
        pacer = _Pacer(interval=self._frame_ms / 1000)
        pacer.start()
        try:
            for offset in range(0, len(pcm), BYTES_PER_FRAME):
                if self._interrupt.is_set():
                    log.debug("播放被打断", played_ms=offset // BYTES_PER_FRAME * self._frame_ms)
                    return PlaybackResult.INTERRUPTED
                frame = pcm[offset : offset + BYTES_PER_FRAME]
                if len(frame) < BYTES_PER_FRAME:
                    frame += b"\x00" * (BYTES_PER_FRAME - len(frame))
                await self._sink.send_frame(frame)
                self._note_sent()
                await pacer.wait()
            return PlaybackResult.COMPLETED
        finally:
            self._playing = False
            self._interrupt.clear()
