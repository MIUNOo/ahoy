# SPDX-License-Identifier: AGPL-3.0-only
"""火山引擎语音服务 v3 标准二进制协议。

ASR 与 TTS 共用同一套帧格式，所以framing 单独抽出来，两边复用::

    ┌────────┬────────┬────────┬────────┐
    │ byte 0 │ byte 1 │ byte 2 │ byte 3 │
    ├────────┼────────┼────────┼────────┤
    │ 版本   │ 消息   │ 序列化 │ 保留   │
    │ +头长  │ +标志  │ +压缩  │        │
    └────────┴────────┴────────┴────────┘

每个字节都是两个 4 位字段拼起来的。头之后按标志位可能跟着序列号或事件码，
再是 4 字节大端的载荷长度，最后是载荷本身（JSON 或裸音频，可 gzip）。

官方文档站是 JS 渲染的，抓不到正文，本模块的字段定义据公开的 demo 代码整理，
并以 :mod:`tests.test_volc_protocol` 和 ``scripts/probe_volc.py`` 对真实服务
做过验证。改动这里务必重跑探针。
"""

from __future__ import annotations

import gzip
import json
import struct
from dataclasses import dataclass
from enum import IntEnum

PROTOCOL_VERSION = 0b0001
DEFAULT_HEADER_SIZE = 0b0001  # 以 4 字节为单位，1 表示头共 4 字节


class MessageType(IntEnum):
    FULL_CLIENT_REQUEST = 0b0001
    AUDIO_ONLY_REQUEST = 0b0010      # ASR：上行音频分片
    FULL_SERVER_RESPONSE = 0b1001
    AUDIO_ONLY_RESPONSE = 0b1011     # TTS：下行合成音频
    ERROR_RESPONSE = 0b1111


class Flags(IntEnum):
    """message_type_specific_flags。"""

    NONE = 0b0000
    POSITIVE_SEQUENCE = 0b0001       # 头后跟一个正序列号
    LAST_NO_SEQUENCE = 0b0010        # 最后一包，不带序列号
    NEGATIVE_SEQUENCE = 0b0011       # 最后一包，带负序列号
    WITH_EVENT = 0b0100              # 头后跟事件码（TTS 双向流式用）


class Serialization(IntEnum):
    NONE = 0b0000
    JSON = 0b0001


class Compression(IntEnum):
    NONE = 0b0000
    GZIP = 0b0001


class ProtocolError(Exception):
    """收到不符合协议的数据。"""


@dataclass(slots=True)
class Message:
    """解析后的一帧。"""

    type: MessageType | int
    flags: int = Flags.NONE
    serialization: Serialization | int = Serialization.NONE
    compression: Compression | int = Compression.NONE
    payload: bytes = b""
    sequence: int | None = None
    event: int | None = None
    session_id: str | None = None
    connect_id: str | None = None
    # 仅 ERROR_RESPONSE 帧携带
    error_code: int | None = None

    @property
    def is_error(self) -> bool:
        return self.type == MessageType.ERROR_RESPONSE

    def error_text(self) -> str:
        """把错误帧整理成一句可读的说明。"""
        detail = self.payload.decode("utf-8", errors="replace") if self.payload else ""
        return f"[{self.error_code}] {detail}".strip()

    @property
    def is_last(self) -> bool:
        return self.flags in (Flags.LAST_NO_SEQUENCE, Flags.NEGATIVE_SEQUENCE) or (
            self.sequence is not None and self.sequence < 0
        )

    def json(self) -> dict:
        """把载荷按 JSON 解出来。非 JSON 载荷会报错。"""
        if not self.payload:
            return {}
        try:
            return json.loads(self.payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolError(f"载荷不是合法 JSON：{self.payload[:80]!r}") from exc


def build(
    message_type: MessageType,
    payload: bytes,
    *,
    flags: int = Flags.NONE,
    serialization: Serialization = Serialization.JSON,
    compression: Compression = Compression.GZIP,
    sequence: int | None = None,
    event: int | None = None,
    session_id: str | None = None,
) -> bytes:
    """拼一帧。

    ``sequence`` 与 ``event`` 只在 flags 声明了对应位时才会写入 —— 多写或漏写
    都会让服务端按错误的偏移解析后面的字段。
    """
    body = gzip.compress(payload) if compression == Compression.GZIP and payload else payload

    header = bytes(
        [
            (PROTOCOL_VERSION << 4) | DEFAULT_HEADER_SIZE,
            (int(message_type) << 4) | int(flags),
            (int(serialization) << 4) | int(compression),
            0x00,
        ]
    )

    optional = b""
    if flags & Flags.WITH_EVENT and event is not None:
        optional += struct.pack(">i", event)
        if session_id is not None:
            encoded = session_id.encode("utf-8")
            optional += struct.pack(">I", len(encoded)) + encoded
    elif sequence is not None:
        optional += struct.pack(">i", sequence)

    return header + optional + struct.pack(">I", len(body)) + body


def parse(raw: bytes) -> Message:
    """解一帧。"""
    if len(raw) < 4:
        raise ProtocolError(f"帧长不足 4 字节：{len(raw)}")

    header_size = (raw[0] & 0x0F) * 4
    message_type = raw[1] >> 4
    flags = raw[1] & 0x0F
    serialization = raw[2] >> 4
    compression = raw[2] & 0x0F

    if header_size < 4 or header_size > len(raw):
        raise ProtocolError(f"头长字段不合理：{header_size}")

    cursor = header_size
    sequence: int | None = None
    event: int | None = None
    session_id: str | None = None

    def take(n: int) -> bytes:
        nonlocal cursor
        if cursor + n > len(raw):
            raise ProtocolError(f"帧在偏移 {cursor} 处提前结束，还需 {n} 字节")
        chunk = raw[cursor : cursor + n]
        cursor += n
        return chunk

    error_code: int | None = None

    # 错误帧在头与载荷长度之间多一个 4 字节错误码。不按这个布局读，
    # 服务端的报错就会解析失败被当成脏数据丢掉 —— 而那往往是排查时唯一的线索。
    if message_type == MessageType.ERROR_RESPONSE:
        error_code = struct.unpack(">I", take(4))[0]
    elif flags & Flags.WITH_EVENT:
        event = struct.unpack(">i", take(4))[0]
        # 部分事件后面跟着 session id（4 字节长度 + 内容）
        if cursor + 4 <= len(raw):
            probe = struct.unpack(">I", raw[cursor : cursor + 4])[0]
            if 0 < probe <= 128 and cursor + 4 + probe + 4 <= len(raw):
                cursor += 4
                session_id = take(probe).decode("utf-8", errors="replace")
    elif flags in (Flags.POSITIVE_SEQUENCE, Flags.NEGATIVE_SEQUENCE):
        sequence = struct.unpack(">i", take(4))[0]

    size = struct.unpack(">I", take(4))[0]
    body = take(size) if size else b""

    if compression == Compression.GZIP and body:
        try:
            body = gzip.decompress(body)
        except (OSError, EOFError) as exc:
            raise ProtocolError("载荷声明为 gzip 但解压失败") from exc

    try:
        typed = MessageType(message_type)
    except ValueError:
        typed = message_type  # 未知类型交给上层决定怎么处理

    return Message(
        type=typed,
        flags=flags,
        serialization=serialization,
        compression=compression,
        payload=body,
        sequence=sequence,
        event=event,
        session_id=session_id,
        error_code=error_code,
    )


@dataclass(frozen=True, slots=True)
class Credentials:
    app_id: str
    access_token: str
    resource_id: str

    @property
    def configured(self) -> bool:
        """App ID 和 Access Token 都有（2026-11-29）。缺一个就一条火山连接都不许开：
        空凭据握手只会换回一串看不懂的 401，还白白记一笔「永久错误」。"""
        return bool(self.app_id.strip() and self.access_token.strip())

    def headers(self, request_id: str, connect_id: str | None = None) -> dict[str, str]:
        headers = {
            "X-Api-App-Key": self.app_id,
            "X-Api-Access-Key": self.access_token,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-Request-Id": request_id,
        }
        if connect_id:
            headers["X-Api-Connect-Id"] = connect_id
        return headers


def json_payload(obj: dict) -> bytes:
    """JSON 序列化为紧凑的 UTF-8 字节。"""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# TTS 双向流式使用的事件码
class TtsEvent(IntEnum):
    START_CONNECTION = 1
    FINISH_CONNECTION = 2
    CONNECTION_STARTED = 50
    CONNECTION_FAILED = 51
    START_SESSION = 100
    FINISH_SESSION = 102
    SESSION_STARTED = 150
    SESSION_FINISHED = 152
    SESSION_FAILED = 153
    TASK_REQUEST = 200
    TTS_SENTENCE_START = 350
    TTS_SENTENCE_END = 351
    TTS_RESPONSE = 352
