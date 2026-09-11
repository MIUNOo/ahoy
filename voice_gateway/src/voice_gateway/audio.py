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
    _next: float = 0.0

    def start(self) -> None:
        self._next = time.monotonic()

    async def wait(self) -> None:
        self._next += self.interval
        delay = self._next - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        # delay <= 0 表示我们已经落后于实时（事件循环被别的任务占住了），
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

    @property
    def is_playing(self) -> bool:
        return self._playing

    def interrupt(self) -> None:
        """中止当前播放。用户一开口就调它，尚未推送的音频立刻作废。"""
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
        pacer = _Pacer(interval=self._frame_ms / 1000)
        pacer.start()
        buffer = bytearray()
        try:
            async for chunk in chunks:
                buffer.extend(chunk)
                while len(buffer) >= BYTES_PER_FRAME:
                    if self._interrupt.is_set():
                        return PlaybackResult.INTERRUPTED
                    frame = bytes(buffer[:BYTES_PER_FRAME])
                    del buffer[:BYTES_PER_FRAME]
                    await self._sink.send_frame(frame)
                    self.frames_sent += 1
                    await pacer.wait()

            if buffer and not self._interrupt.is_set():
                await self._sink.send_frame(
                    bytes(buffer) + b"\x00" * (BYTES_PER_FRAME - len(buffer))
                )
                self.frames_sent += 1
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
                self.frames_sent += 1
                await pacer.wait()
            return PlaybackResult.COMPLETED
        finally:
            self._playing = False
            self._interrupt.clear()
