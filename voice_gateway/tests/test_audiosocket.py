# SPDX-License-Identifier: AGPL-3.0-only
"""AudioSocket 协议层测试。不依赖 Asterisk，纯粹验证编解码与连接语义。"""

from __future__ import annotations

import asyncio
import uuid as uuid_mod

import pytest

from voice_gateway.audiosocket import (
    AudioSocketConnection,
    ErrorCode,
    Frame,
    FrameType,
    ProtocolError,
    encode_audio,
    encode_terminate,
    read_frame,
    split_frames,
    start_server,
)
from voice_gateway.constants import BYTES_PER_FRAME

CALL_UUID = uuid_mod.UUID("3f2504e0-4f89-11d3-9a0c-0305e82c3301")


def _reader_from(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


def _uuid_frame(value: uuid_mod.UUID = CALL_UUID) -> bytes:
    return Frame(FrameType.UUID, value.bytes).encode()


class TestFrameEncoding:
    def test_header_is_type_plus_big_endian_length(self):
        encoded = Frame(FrameType.AUDIO, b"\x01\x02\x03").encode()
        assert encoded[0] == 0x10
        assert encoded[1:3] == b"\x00\x03"
        assert encoded[3:] == b"\x01\x02\x03"

    def test_terminate_has_empty_payload(self):
        assert encode_terminate() == b"\x00\x00\x00"

    def test_payload_over_16_bits_is_rejected(self):
        with pytest.raises(ProtocolError, match="超出"):
            Frame(FrameType.AUDIO, b"\x00" * 65536).encode()

    def test_audio_helper_matches_frame_encode(self):
        pcm = b"\xab\xcd" * 160
        assert encode_audio(pcm) == Frame(FrameType.AUDIO, pcm).encode()


class TestSplitFrames:
    def test_exact_multiple_is_left_alone(self):
        chunks = split_frames(b"\x11" * (BYTES_PER_FRAME * 3))
        assert len(chunks) == 3
        assert all(len(c) == BYTES_PER_FRAME for c in chunks)

    def test_tail_is_padded_with_silence(self):
        chunks = split_frames(b"\x11" * (BYTES_PER_FRAME + 10))
        assert len(chunks) == 2
        assert chunks[1] == b"\x11" * 10 + b"\x00" * (BYTES_PER_FRAME - 10)

    def test_empty_input_yields_nothing(self):
        assert split_frames(b"") == []


class TestReadFrame:
    async def test_reads_payload_frame(self):
        frame = await read_frame(_reader_from(encode_audio(b"\xaa" * 320)))
        assert frame is not None
        assert frame.type == FrameType.AUDIO
        assert frame.payload == b"\xaa" * 320

    async def test_reads_zero_length_frame(self):
        frame = await read_frame(_reader_from(encode_terminate()))
        assert frame is not None
        assert frame.type == FrameType.TERMINATE
        assert frame.payload == b""

    async def test_clean_eof_returns_none(self):
        assert await read_frame(_reader_from(b"")) is None

    async def test_truncated_payload_raises(self):
        # 声明 320 字节载荷但只给 10 字节
        truncated = bytes([FrameType.AUDIO]) + (320).to_bytes(2, "big") + b"\x00" * 10
        with pytest.raises(ProtocolError, match="提前结束"):
            await read_frame(_reader_from(truncated))

    async def test_unknown_frame_type_is_passed_through(self):
        raw = bytes([0x42]) + (1).to_bytes(2, "big") + b"\x99"
        frame = await read_frame(_reader_from(raw))
        assert frame is not None
        assert frame.type == 0x42
        assert not isinstance(frame.type, FrameType)

    async def test_error_frame_carries_code(self):
        raw = Frame(FrameType.ERROR, bytes([ErrorCode.WRITE])).encode()
        frame = await read_frame(_reader_from(raw))
        assert frame is not None
        assert frame.type == FrameType.ERROR
        assert ErrorCode(frame.payload[0]) is ErrorCode.WRITE


class TestHandshake:
    async def test_parses_uuid_frame(self):
        conn = AudioSocketConnection(_reader_from(_uuid_frame()), _DummyWriter())
        assert await conn.handshake() == str(CALL_UUID)
        assert conn.call_uuid == str(CALL_UUID)

    async def test_rejects_non_uuid_first_frame(self):
        conn = AudioSocketConnection(_reader_from(encode_audio(b"\x00" * 320)), _DummyWriter())
        with pytest.raises(ProtocolError, match="期待 UUID 帧"):
            await conn.handshake()

    async def test_rejects_wrong_uuid_length(self):
        bad = Frame(FrameType.UUID, b"\x01\x02\x03").encode()
        conn = AudioSocketConnection(_reader_from(bad), _DummyWriter())
        with pytest.raises(ProtocolError, match="16 字节"):
            await conn.handshake()

    async def test_closed_connection_during_handshake(self):
        conn = AudioSocketConnection(_reader_from(b""), _DummyWriter())
        with pytest.raises(ProtocolError, match="连接被关闭"):
            await conn.handshake()


class TestAudioIteration:
    async def test_stops_at_terminate_frame(self):
        stream = (
            encode_audio(b"\x01" * 320)
            + encode_audio(b"\x02" * 320)
            + encode_terminate()
            + encode_audio(b"\x03" * 320)  # 挂断之后的内容不应被读到
        )
        conn = AudioSocketConnection(_reader_from(stream), _DummyWriter())
        chunks = [c async for c in conn.audio()]
        assert chunks == [b"\x01" * 320, b"\x02" * 320]

    async def test_non_audio_frames_are_skipped(self):
        stream = (
            Frame(FrameType.DTMF, b"5").encode()
            + encode_audio(b"\x07" * 320)
            + encode_terminate()
        )
        conn = AudioSocketConnection(_reader_from(stream), _DummyWriter())
        chunks = [c async for c in conn.audio()]
        assert chunks == [b"\x07" * 320]

    async def test_dtmf_visible_on_frames_iterator(self):
        stream = Frame(FrameType.DTMF, b"5").encode() + encode_terminate()
        conn = AudioSocketConnection(_reader_from(stream), _DummyWriter())
        types = [f.type async for f in conn.frames()]
        assert types == [FrameType.DTMF]


class TestTransportAdapter:
    """AudioSocketTransport 把线上帧映射成 session 面对的传输层事件。"""

    def _transport(self, stream: bytes):
        from voice_gateway.audiosocket import AudioSocketTransport

        return AudioSocketTransport(
            AudioSocketConnection(_reader_from(stream), _DummyWriter())
        )

    async def test_audio_frames_become_audio_events(self):
        from voice_gateway.transport import AudioIn

        stream = encode_audio(b"\x01" * 320) + encode_terminate()
        events = [e async for e in self._transport(stream).events()]
        assert events == [AudioIn(b"\x01" * 320)]

    async def test_dtmf_frames_become_dtmf_events(self):
        from voice_gateway.transport import DtmfIn

        stream = Frame(FrameType.DTMF, b"5").encode() + encode_terminate()
        events = [e async for e in self._transport(stream).events()]
        assert events == [DtmfIn("5")]

    async def test_error_frames_are_digested_not_forwarded(self):
        """传输层的杂音不进事件流——session 对它无事可做。"""
        stream = (
            Frame(FrameType.ERROR, b"\x02").encode()
            + encode_audio(b"\x07" * 320)
            + encode_terminate()
        )
        events = [e async for e in self._transport(stream).events()]
        assert len(events) == 1

    async def test_an_empty_dtmf_payload_is_dropped(self):
        stream = Frame(FrameType.DTMF, b" ").encode() + encode_terminate()
        events = [e async for e in self._transport(stream).events()]
        assert events == []


class TestServerRoundTrip:
    async def test_handshake_and_bidirectional_audio(self):
        """起真实 TCP 服务端，模拟 Asterisk 侧客户端跑一次完整交互。"""
        received: list[bytes] = []
        done = asyncio.Event()

        async def handler(conn: AudioSocketConnection) -> None:
            await conn.handshake()
            async for pcm in conn.audio():
                received.append(pcm)
            await conn.send_audio(b"\x55" * BYTES_PER_FRAME)
            await conn.hangup()
            done.set()

        server = await start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(_uuid_frame())
        writer.write(encode_audio(b"\x21" * BYTES_PER_FRAME))
        writer.write(encode_terminate())
        await writer.drain()

        reply = await asyncio.wait_for(read_frame(reader), 5)
        assert reply is not None
        assert reply.type == FrameType.AUDIO
        assert reply.payload == b"\x55" * BYTES_PER_FRAME

        closing = await asyncio.wait_for(read_frame(reader), 5)
        assert closing is not None
        assert closing.type == FrameType.TERMINATE

        await asyncio.wait_for(done.wait(), 5)
        assert received == [b"\x21" * BYTES_PER_FRAME]

        writer.close()
        server.close()
        await server.wait_closed()

    async def test_long_pcm_is_split_into_20ms_frames(self):
        sent: list[Frame] = []
        done = asyncio.Event()

        async def handler(conn: AudioSocketConnection) -> None:
            await conn.handshake()
            await conn.send_audio(b"\x33" * (BYTES_PER_FRAME * 3))
            await conn.hangup()
            done.set()

        server = await start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(_uuid_frame())
        await writer.drain()

        for _ in range(3):
            frame = await asyncio.wait_for(read_frame(reader), 5)
            assert frame is not None
            sent.append(frame)

        assert all(f.type == FrameType.AUDIO for f in sent)
        assert all(len(f.payload) == BYTES_PER_FRAME for f in sent)

        await asyncio.wait_for(done.wait(), 5)
        writer.close()
        server.close()
        await server.wait_closed()


class _DummyWriter:
    """够用的 StreamWriter 替身，供不涉及真实 socket 的测试使用。"""

    def __init__(self) -> None:
        self.buffer = bytearray()
        self._closing = False

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        return None

    def get_extra_info(self, _name: str):
        return ("127.0.0.1", 5060)

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True

    async def wait_closed(self) -> None:
        return None
