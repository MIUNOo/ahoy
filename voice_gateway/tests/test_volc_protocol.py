# SPDX-License-Identifier: AGPL-3.0-only
"""火山引擎 v3 二进制协议测试。

字段偏移错一个字节，服务端就会把后面的内容全解错，而这类错误在真实连接上
往往表现为"没反应"，极难排查。所以这里对每个字段的位置逐一钉死。
"""

from __future__ import annotations

import gzip
import json
import struct

import pytest

from voice_gateway.volc_protocol import (
    Compression,
    Credentials,
    Flags,
    MessageType,
    ProtocolError,
    Serialization,
    TtsEvent,
    build,
    json_payload,
    parse,
)


class TestHeaderLayout:
    def test_first_byte_is_version_and_header_size(self):
        raw = build(MessageType.FULL_CLIENT_REQUEST, b"{}", compression=Compression.NONE)
        assert raw[0] == 0x11  # 版本 1，头长 1*4 字节

    def test_second_byte_packs_type_and_flags(self):
        raw = build(
            MessageType.AUDIO_ONLY_REQUEST,
            b"x",
            flags=Flags.NEGATIVE_SEQUENCE,
            sequence=-5,
            compression=Compression.NONE,
        )
        assert raw[1] >> 4 == MessageType.AUDIO_ONLY_REQUEST
        assert raw[1] & 0x0F == Flags.NEGATIVE_SEQUENCE

    def test_third_byte_packs_serialization_and_compression(self):
        raw = build(
            MessageType.FULL_CLIENT_REQUEST,
            b"{}",
            serialization=Serialization.JSON,
            compression=Compression.GZIP,
        )
        assert raw[2] >> 4 == Serialization.JSON
        assert raw[2] & 0x0F == Compression.GZIP

    def test_fourth_byte_is_reserved_zero(self):
        raw = build(MessageType.FULL_CLIENT_REQUEST, b"{}", compression=Compression.NONE)
        assert raw[3] == 0x00


class TestSequenceFraming:
    def test_positive_sequence_precedes_payload_size(self):
        raw = build(
            MessageType.AUDIO_ONLY_REQUEST,
            b"abcd",
            flags=Flags.POSITIVE_SEQUENCE,
            sequence=7,
            serialization=Serialization.NONE,
            compression=Compression.NONE,
        )
        assert struct.unpack(">i", raw[4:8])[0] == 7
        assert struct.unpack(">I", raw[8:12])[0] == 4
        assert raw[12:] == b"abcd"

    def test_negative_sequence_round_trips(self):
        raw = build(
            MessageType.AUDIO_ONLY_REQUEST,
            b"",
            flags=Flags.NEGATIVE_SEQUENCE,
            sequence=-12,
            serialization=Serialization.NONE,
            compression=Compression.NONE,
        )
        message = parse(raw)
        assert message.sequence == -12
        assert message.is_last

    def test_no_sequence_written_when_flag_absent(self):
        raw = build(
            MessageType.FULL_CLIENT_REQUEST,
            b"{}",
            flags=Flags.NONE,
            compression=Compression.NONE,
        )
        # 头之后应直接是载荷长度
        assert struct.unpack(">I", raw[4:8])[0] == 2


class TestCompression:
    def test_gzip_payload_round_trips(self):
        payload = json_payload({"hello": "世界"})
        raw = build(MessageType.FULL_CLIENT_REQUEST, payload, compression=Compression.GZIP)
        assert parse(raw).payload == payload

    def test_gzip_actually_compresses(self):
        payload = b"a" * 5000
        raw = build(
            MessageType.AUDIO_ONLY_REQUEST,
            payload,
            serialization=Serialization.NONE,
            compression=Compression.GZIP,
        )
        assert len(raw) < len(payload) // 2

    def test_uncompressed_payload_round_trips(self):
        raw = build(
            MessageType.AUDIO_ONLY_REQUEST,
            b"\x01\x02",
            serialization=Serialization.NONE,
            compression=Compression.NONE,
        )
        assert parse(raw).payload == b"\x01\x02"

    def test_empty_payload_is_not_gzipped(self):
        raw = build(MessageType.AUDIO_ONLY_REQUEST, b"", compression=Compression.GZIP)
        assert parse(raw).payload == b""

    def test_corrupt_gzip_is_reported(self):
        header = bytes([0x11, 0x10, 0x11, 0x00])
        bad = header + struct.pack(">I", 4) + b"\x00\x01\x02\x03"
        with pytest.raises(ProtocolError, match="gzip"):
            parse(bad)


class TestEventFraming:
    def test_event_precedes_session_id(self):
        session = "abc-123"
        raw = build(
            MessageType.FULL_CLIENT_REQUEST,
            b"{}",
            flags=Flags.WITH_EVENT,
            event=int(TtsEvent.START_SESSION),
            session_id=session,
            compression=Compression.NONE,
        )
        assert struct.unpack(">i", raw[4:8])[0] == TtsEvent.START_SESSION
        size = struct.unpack(">I", raw[8:12])[0]
        assert size == len(session)
        assert raw[12 : 12 + size].decode() == session

    def test_event_without_session_id(self):
        raw = build(
            MessageType.FULL_CLIENT_REQUEST,
            b"{}",
            flags=Flags.WITH_EVENT,
            event=int(TtsEvent.START_CONNECTION),
            compression=Compression.NONE,
        )
        message = parse(raw)
        assert message.event == TtsEvent.START_CONNECTION

    def test_server_event_frame_parses(self):
        """复刻真实服务返回的 StartSession 响应（头字节 11 94 10 00）。"""
        session = "544281ff-5218-4352-af8e-3915f40c0fc8"
        payload = b"{}"
        raw = (
            bytes([0x11, 0x94, 0x10, 0x00])
            + struct.pack(">i", 150)
            + struct.pack(">I", len(session))
            + session.encode()
            + struct.pack(">I", len(payload))
            + payload
        )
        message = parse(raw)
        assert message.event == TtsEvent.SESSION_STARTED
        assert message.session_id == session
        assert message.json() == {}


class TestParsing:
    def test_json_helper_decodes_payload(self):
        raw = build(MessageType.FULL_SERVER_RESPONSE, json_payload({"text": "你好"}))
        assert parse(raw).json() == {"text": "你好"}

    def test_json_on_binary_payload_raises(self):
        raw = build(
            MessageType.AUDIO_ONLY_RESPONSE,
            b"\x80\x81\x82",
            serialization=Serialization.NONE,
            compression=Compression.NONE,
        )
        with pytest.raises(ProtocolError, match="JSON"):
            parse(raw).json()

    def test_empty_payload_json_is_empty_dict(self):
        raw = build(MessageType.FULL_SERVER_RESPONSE, b"", compression=Compression.NONE)
        assert parse(raw).json() == {}

    def test_error_frame_carries_a_code_before_the_payload(self):
        """错误帧在头与载荷长度之间多一个 4 字节错误码。

        漏读这个字段会让整帧解析失败，服务端的报错就被当成脏数据丢掉 ——
        排查时唯一的线索没了。这个 bug 真实发生过。
        """
        detail = b'{"error":"invalid voice type"}'
        raw = (
            bytes([0x11, 0xF0, 0x10, 0x00])
            + struct.pack(">I", 45000000)
            + struct.pack(">I", len(detail))
            + detail
        )
        message = parse(raw)
        assert message.is_error
        assert message.error_code == 45000000
        assert "invalid voice type" in message.error_text()
        assert "45000000" in message.error_text()

    def test_error_text_survives_an_empty_payload(self):
        raw = (
            bytes([0x11, 0xF0, 0x10, 0x00])
            + struct.pack(">I", 55000031)
            + struct.pack(">I", 0)
        )
        message = parse(raw)
        assert message.error_code == 55000031
        assert message.error_text() == "[55000031]"

    def test_non_error_frames_have_no_error_code(self):
        raw = build(MessageType.FULL_SERVER_RESPONSE, b"{}", compression=Compression.NONE)
        assert parse(raw).error_code is None

    def test_unknown_message_type_survives(self):
        raw = bytearray(
            build(MessageType.FULL_SERVER_RESPONSE, b"{}", compression=Compression.NONE)
        )
        raw[1] = (0x7 << 4) | 0x0
        message = parse(bytes(raw))
        assert message.type == 0x7

    def test_short_frame_raises(self):
        with pytest.raises(ProtocolError, match="不足 4 字节"):
            parse(b"\x11\x10")

    def test_truncated_payload_raises(self):
        header = bytes([0x11, 0x10, 0x10, 0x00])
        truncated = header + struct.pack(">I", 100) + b"short"
        with pytest.raises(ProtocolError, match="提前结束"):
            parse(truncated)

    def test_absurd_header_size_raises(self):
        with pytest.raises(ProtocolError, match="头长"):
            parse(bytes([0x1F, 0x10, 0x10, 0x00]) + b"\x00" * 4)


class TestRealServerResponse:
    def test_parses_an_actual_asr_result(self):
        """用真实服务返回过的载荷结构验证解析（见 scripts/probe_volc.py 的输出）。"""
        payload = {
            "audio_info": {"duration": 13998},
            "result": {
                "text": "hello，你好，测试成功，测试测试12345。",
                "utterances": [
                    {
                        "definite": True,
                        "start_time": 7202,
                        "end_time": 11982,
                        "text": "hello，你好，测试成功，测试测试12345。",
                    }
                ],
            },
        }
        raw = build(
            MessageType.FULL_SERVER_RESPONSE,
            json_payload(payload),
            flags=Flags.NEGATIVE_SEQUENCE,
            sequence=-141,
        )
        message = parse(raw)
        assert message.is_last
        assert message.json()["result"]["utterances"][0]["definite"] is True

    def test_gzip_flag_matches_real_frames(self):
        """真实服务发来的响应头是 11 91 10 00：JSON 未压缩。"""
        payload = json.dumps({"result": {"text": "x"}}).encode()
        raw = (
            bytes([0x11, 0x91, 0x10, 0x00])
            + struct.pack(">i", 1)
            + struct.pack(">I", len(payload))
            + payload
        )
        message = parse(raw)
        assert message.compression == Compression.NONE
        assert message.sequence == 1
        assert message.json()["result"]["text"] == "x"


class TestCredentials:
    def test_headers_carry_all_required_fields(self):
        creds = Credentials("app", "token", "volc.bigasr.sauc.duration")
        headers = creds.headers("req-1", connect_id="conn-1")
        assert headers["X-Api-App-Key"] == "app"
        assert headers["X-Api-Access-Key"] == "token"
        assert headers["X-Api-Resource-Id"] == "volc.bigasr.sauc.duration"
        assert headers["X-Api-Request-Id"] == "req-1"
        assert headers["X-Api-Connect-Id"] == "conn-1"

    def test_connect_id_is_optional(self):
        headers = Credentials("a", "b", "c").headers("req-1")
        assert "X-Api-Connect-Id" not in headers

    def test_json_payload_is_compact_utf8(self):
        raw = json_payload({"text": "中文", "n": 1})
        assert b" " not in raw
        assert json.loads(raw.decode("utf-8"))["text"] == "中文"

    def test_gzip_round_trip_of_json_payload(self):
        payload = json_payload({"a": "中文"})
        assert gzip.decompress(gzip.compress(payload)) == payload
