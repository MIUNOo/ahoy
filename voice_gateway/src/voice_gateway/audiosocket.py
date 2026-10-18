# SPDX-License-Identifier: AGPL-3.0-only
"""Asterisk AudioSocket 协议实现。

AudioSocket 是 Asterisk 16.6+ 内置的一个极简 TCP 协议，把通道音频双向流给外部程序。
帧格式固定为::

    ┌────────┬──────────────┬─────────────┐
    │ 1 字节 │    2 字节     │  N 字节      │
    │  类型  │ 载荷长度(BE)  │   载荷       │
    └────────┴──────────────┴─────────────┘

握手时 Asterisk 先发一个 UUID 帧（拨号计划里 ``AudioSocket(uuid, host:port)``
的第一个参数），随后是连续的音频帧。音频恒为 8kHz / 16bit / 单声道小端 PCM，
每帧 20ms = 320 字节。

本模块只负责协议编解码与连接读写，不含任何语音处理逻辑。
播放节奏控制、打断、VAD 都在 session.py 里。
"""

from __future__ import annotations

import asyncio
import uuid as uuid_mod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from enum import IntEnum

import structlog

from .constants import BYTES_PER_FRAME
from .transport import AudioIn, DtmfIn, TransportEvent

log = structlog.get_logger(__name__)

HEADER_SIZE = 3
MAX_PAYLOAD = 0xFFFF


class FrameType(IntEnum):
    """AudioSocket 帧类型。"""

    TERMINATE = 0x00  # 挂断，载荷为空
    UUID = 0x01       # 通话标识，载荷 16 字节
    DTMF = 0x03       # 按键，载荷 1 字节 ASCII
    AUDIO = 0x10      # 音频载荷，8kHz/16bit/mono LE PCM
    ERROR = 0xFF      # 错误，载荷 1 字节错误码


class ErrorCode(IntEnum):
    """ERROR 帧的错误码（对应 Asterisk 的 AST_AUDIOSOCKET_ERR_*）。"""

    NONE = 0x00
    MEMORY = 0x01
    WRITE = 0x02
    FRAME = 0x03


class ProtocolError(Exception):
    """收到不符合协议的数据。"""


@dataclass(frozen=True, slots=True)
class Frame:
    type: FrameType | int
    payload: bytes

    def encode(self) -> bytes:
        if len(self.payload) > MAX_PAYLOAD:
            raise ProtocolError(f"载荷 {len(self.payload)} 字节超出 16 位长度上限")
        return bytes([int(self.type)]) + len(self.payload).to_bytes(2, "big") + self.payload


def encode_audio(pcm: bytes) -> bytes:
    return Frame(FrameType.AUDIO, pcm).encode()


def encode_terminate() -> bytes:
    return Frame(FrameType.TERMINATE, b"").encode()


def split_frames(pcm: bytes, frame_bytes: int = BYTES_PER_FRAME) -> list[bytes]:
    """把任意长度的 PCM 切成整帧。

    尾部不足一帧的部分用静音补齐——AudioSocket 对帧长没有硬性要求，但保持
    20ms 对齐可以让下游的节奏控制和打断时的丢弃粒度保持一致。
    """
    if not pcm:
        return []
    chunks = [pcm[i : i + frame_bytes] for i in range(0, len(pcm), frame_bytes)]
    last = chunks[-1]
    if len(last) < frame_bytes:
        chunks[-1] = last + b"\x00" * (frame_bytes - len(last))
    return chunks


async def read_frame(reader: asyncio.StreamReader) -> Frame | None:
    """读一帧。连接正常关闭时返回 None。"""
    try:
        header = await reader.readexactly(HEADER_SIZE)
    except (asyncio.IncompleteReadError, ConnectionResetError):
        return None

    length = int.from_bytes(header[1:3], "big")
    if length == 0:
        return Frame(_as_frame_type(header[0]), b"")

    try:
        payload = await reader.readexactly(length)
    except (asyncio.IncompleteReadError, ConnectionResetError) as exc:
        raise ProtocolError(f"帧声明 {length} 字节载荷但连接提前结束") from exc

    return Frame(_as_frame_type(header[0]), payload)


def _as_frame_type(raw: int) -> FrameType | int:
    try:
        return FrameType(raw)
    except ValueError:
        # 未知类型不当作致命错误：Asterisk 后续版本可能加新帧类型，
        # 上层按需忽略即可。
        return raw


class AudioSocketConnection:
    """一通电话的 AudioSocket 连接。"""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._call_uuid: str | None = None
        self._closed = False

    @property
    def call_uuid(self) -> str | None:
        """握手时 Asterisk 送来的 UUID，在收到 UUID 帧之前为 None。"""
        return self._call_uuid

    @property
    def peer(self) -> str:
        addr = self._writer.get_extra_info("peername")
        return f"{addr[0]}:{addr[1]}" if addr else "unknown"

    async def handshake(self, timeout: float = 5.0) -> str:
        """等待并解析 UUID 帧，返回通话 UUID。

        Asterisk 总是先发 UUID 帧。在拿到它之前不应开始任何语音处理，
        因为呼出播报正是靠这个 UUID 关联到具体任务的。
        """
        frame = await asyncio.wait_for(read_frame(self._reader), timeout)
        if frame is None:
            raise ProtocolError("握手期间连接被关闭")
        if frame.type != FrameType.UUID:
            raise ProtocolError(f"期待 UUID 帧，实际收到类型 0x{int(frame.type):02x}")
        if len(frame.payload) != 16:
            raise ProtocolError(f"UUID 帧载荷应为 16 字节，实际 {len(frame.payload)}")

        self._call_uuid = str(uuid_mod.UUID(bytes=frame.payload))
        return self._call_uuid

    async def frames(self) -> AsyncIterator[Frame]:
        """迭代握手之后的所有帧，直到对端挂断或关闭连接。"""
        while not self._closed:
            frame = await read_frame(self._reader)
            if frame is None or frame.type == FrameType.TERMINATE:
                break
            yield frame

    async def audio(self) -> AsyncIterator[bytes]:
        """只迭代音频载荷，忽略其它帧类型。"""
        async for frame in self.frames():
            if frame.type == FrameType.AUDIO:
                yield frame.payload

    async def send_audio(self, pcm: bytes) -> None:
        """发送音频。调用方负责节奏控制，本方法不做限速。"""
        if self._closed or not pcm:
            return
        payload = b"".join(encode_audio(chunk) for chunk in split_frames(pcm))
        self._writer.write(payload)
        await self._writer.drain()

    async def send_frame(self, pcm_frame: bytes) -> None:
        """发送单个 20ms 音频帧，供节奏控制器逐帧推送。"""
        if self._closed:
            return
        self._writer.write(encode_audio(pcm_frame))
        await self._writer.drain()

    async def hangup(self) -> None:
        """请求 Asterisk 挂断通话。"""
        if self._closed:
            return
        self._closed = True
        try:
            self._writer.write(encode_terminate())
            await self._writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        await self.close()

    async def close(self) -> None:
        self._closed = True
        if not self._writer.is_closing():
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except (ConnectionResetError, BrokenPipeError):
                pass


class AudioSocketTransport:
    """把 AudioSocket 连接适配成 session 面对的 :class:`~voice_gateway.transport.Transport`。"""

    def __init__(self, conn: AudioSocketConnection) -> None:
        self._conn = conn

    async def events(self) -> AsyncIterator[TransportEvent]:
        async for frame in self._conn.frames():
            if frame.type == FrameType.AUDIO:
                yield AudioIn(frame.payload)
            elif frame.type == FrameType.DTMF:
                # 实测走不到这里：app_audiosocket 只转发音频帧。保留是因为
                # 协议本身定义了这个帧类型，将来若换成 ARI 外部媒体就会生效。
                # 真正的按键入口是网关侧的 ARI 事件，直接调 session.on_dtmf()。
                digit = frame.payload.decode("ascii", "replace").strip()
                if digit:
                    log.info("AudioSocket 送来按键", digit=digit)
                    yield DtmfIn(digit)
            elif frame.type == FrameType.ERROR:
                # 传输层自己的杂音，session 对它无事可做，就地消化。
                log.warning("AudioSocket 报错", code=frame.payload.hex())

    async def send_frame(self, pcm_frame: bytes) -> None:
        await self._conn.send_frame(pcm_frame)

    async def hangup(self) -> None:
        await self._conn.hangup()


Handler = Callable[[AudioSocketConnection], Awaitable[None]]


async def start_server(handler: Handler, host: str, port: int) -> asyncio.Server:
    """起一个 AudioSocket 服务端，每通电话调用一次 handler。"""

    async def _on_connect(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        conn = AudioSocketConnection(reader, writer)
        try:
            await handler(conn)
        finally:
            await conn.close()

    return await asyncio.start_server(_on_connect, host, port)
