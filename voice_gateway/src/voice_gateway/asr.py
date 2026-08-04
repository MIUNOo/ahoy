"""火山引擎流式语音识别客户端。

一通电话对应一个识别会话：音频持续喂进去，识别结果持续流出来。

结果分两种，用 ``definite`` 区分：

- ``definite=False`` —— 中间结果，会随着后续音频被改写。用来做「用户开口了」
  的即时判断（触发打断），不能拿来当指令。
- ``definite=True`` —— 一句话说完了，文本已定稿。这才是送去理解意图的输入。

协议实现见 :mod:`voice_gateway.volc_protocol`，帧格式已用真实服务验证
（``scripts/probe_volc.py``）。音频直接按 8kHz 送，与电话链路一致，不需重采样。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import structlog
import websockets

from .constants import SAMPLE_RATE, SAMPLE_WIDTH
from .volc_protocol import (
    Compression,
    Credentials,
    Flags,
    MessageType,
    ProtocolError,
    Serialization,
    build,
    json_payload,
    parse,
)

log = structlog.get_logger(__name__)

ASR_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel"
# 与控制台开通的「流式语音识别大模型 小时版」对应
ASR_RESOURCE_ID = "volc.bigasr.sauc.duration"

# 一通电话里最多重建几次会话。设上限是为了在服务端持续拒绝时不至于疯狂重试，
# 正常通话用不到一两次。
MAX_RECONNECTS = 10

# 上行分片时长。AudioSocket 的帧是 20ms，直接转发意味着每秒 50 次
# gzip + websocket 发送；攒到 100ms 再发，次数降到 1/5，gzip 在大载荷上
# 也更划算。代价是识别结果最多晚 80ms —— 相对于秒级的端点检测可以忽略。
UPLINK_CHUNK_MS = 100


@dataclass(frozen=True, slots=True)
class Transcript:
    """一条识别结果。"""

    text: str
    definite: bool
    start_ms: int | None = None
    end_ms: int | None = None

    @property
    def is_empty(self) -> bool:
        return not self.text.strip()


class AsrError(Exception):
    pass


def _extract(payload: dict, emitted: set[tuple[int | None, int | None]]) -> list[Transcript]:
    """从一帧响应里抽出所有值得上报的结果。

    服务端是**逐句累积**的：``utterances`` 数组里，已说完的句子标 ``definite: true``
    并一直留在数组里，只有最后一条是正在说的那句（``definite: false``）。而顶层的
    ``text`` 是所有句子拼起来的全文。

    所以不能"看最后一句的 definite" —— 那永远是进行中的那句，结果就是已经说完的
    句子全被忽略，一辈子等不到定稿。正确做法是逐句看，某句第一次变成 definite
    时把它作为一条独立指令上报，用 ``emitted`` 记录已报过的句子避免重复。
    """
    result = payload.get("result")
    if not isinstance(result, dict):
        return []

    utterances = result.get("utterances")
    if not isinstance(utterances, list) or not utterances:
        # 没有断句信息时退回全文，按中间结果处理
        text = result.get("text") or ""
        return [Transcript(text=text, definite=False)] if text else []

    out: list[Transcript] = []
    for utterance in utterances:
        if not isinstance(utterance, dict):
            continue
        text = (utterance.get("text") or "").strip()
        if not text:
            continue

        start_ms = utterance.get("start_time")
        end_ms = utterance.get("end_time")

        if utterance.get("definite"):
            key = (start_ms, end_ms)
            if key in emitted:
                continue
            emitted.add(key)
            out.append(
                Transcript(text=text, definite=True, start_ms=start_ms, end_ms=end_ms)
            )
        else:
            out.append(
                Transcript(text=text, definite=False, start_ms=start_ms, end_ms=end_ms)
            )
    return out


class AsrSession:
    """一次流式识别会话。

    用法::

        async with AsrSession(creds) as asr:
            asyncio.create_task(pump_audio(asr))
            async for transcript in asr.results():
                ...
    """

    def __init__(
        self,
        credentials: Credentials,
        *,
        uid: str = "speech2agent",
        connect_timeout: float = 10.0,
        end_window_size_ms: int = 800,
        force_to_speech_time_ms: int = 1000,
    ) -> None:
        self._creds = credentials
        self._uid = uid
        self._connect_timeout = connect_timeout
        self._end_window_size_ms = end_window_size_ms
        self._force_to_speech_time_ms = force_to_speech_time_ms
        self._ws: websockets.ClientConnection | None = None
        self._results: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._reader: asyncio.Task | None = None
        self._sequence = 1
        self._finished = False
        self._reconnects = 0
        # 已经上报过的定稿句子，按 (start_ms, end_ms) 去重 —— 服务端会把
        # 说完的句子一直留在 utterances 数组里反复发回来。
        self._emitted: set[tuple[int | None, int | None]] = set()
        # 攒够一整片再发，见 UPLINK_CHUNK_MS
        self._buffer = bytearray()
        self._chunk_bytes = SAMPLE_RATE * SAMPLE_WIDTH * UPLINK_CHUNK_MS // 1000
        # 上行时间轴校准，见 _catch_up()
        self._first_audio_at: float | None = None
        self._sent_ms = 0
        # 压着一片不发。结束标志必须由最后一片**真实音频**承载：
        # 发一个空载荷的结束包会被服务端判为异常，连接直接 1006 断开，
        # 定稿结果也就永远拿不到了。
        self._pending: bytes | None = None

    async def __aenter__(self) -> AsrSession:
        await self.connect()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    async def connect(self) -> None:
        request_id = str(uuid.uuid4())
        headers = self._creds.headers(request_id, connect_id=str(uuid.uuid4()))
        log.debug("连接 ASR", request_id=request_id)

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(ASR_URL, additional_headers=headers, max_size=None),
                self._connect_timeout,
            )
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
            raise AsrError(f"连接 ASR 失败：{exc}") from exc

        config = {
            "user": {"uid": self._uid},
            "audio": {
                "format": "pcm",
                "codec": "raw",
                "rate": SAMPLE_RATE,
                "bits": SAMPLE_WIDTH * 8,
                "channel": 1,
            },
            "request": {
                "model_name": "bigmodel",
                "enable_itn": True,
                "enable_punc": True,
                "show_utterances": True,
                # 这两个参数决定「一句话说完了」多久能被判定，直接决定回复延迟。
                #
                # force_to_speech_time 的默认值是 10000ms —— 不配置它的话，
                # **音频前 10 秒内根本不会判停**，第一句回复必然等十秒以上。
                # 这不是网络或模型慢，纯粹是个没配的默认值。
                #
                # end_window_size 是静音多久算说完，配了它就按静音时长断句
                # 而不走语义分句（vad_segment_duration 随之失效）。
                "end_window_size": self._end_window_size_ms,
                "force_to_speech_time": self._force_to_speech_time_ms,
            },
        }
        await self._ws.send(
            build(
                MessageType.FULL_CLIENT_REQUEST,
                json_payload(config),
                flags=Flags.POSITIVE_SEQUENCE,
                sequence=self._sequence,
                serialization=Serialization.JSON,
                compression=Compression.GZIP,
            )
        )
        log.info("ASR 会话已建立", end_window_ms=self._end_window_size_ms)
        self._reader = asyncio.create_task(self._read_loop(), name="asr-reader")

    async def feed(self, pcm: bytes) -> None:
        """送一段音频。会话已结束时静默忽略。

        入向是 20ms 的 AudioSocket 帧，这里攒到 :data:`UPLINK_CHUNK_MS` 再发。
        实际发出的还是上一片 —— 当前这片被压下来，以便在 :meth:`finish` 时
        用它承载结束标志（空载荷的结束包会被服务端判为异常）。
        """
        if self._finished or not pcm:
            return

        if self._first_audio_at is None:
            self._first_audio_at = time.monotonic()

        self._buffer.extend(pcm)
        await self._catch_up()
        while len(self._buffer) >= self._chunk_bytes:
            chunk = bytes(self._buffer[: self._chunk_bytes])
            del self._buffer[: self._chunk_bytes]
            previous, self._pending = self._pending, chunk
            if previous is None:
                continue
            if self._ws is None:
                await self._reconnect()
                if self._ws is None:
                    return
            await self._send_audio(previous, last=False)

    async def _catch_up(self) -> None:
        """按真实时钟给上行补齐静音。

        实测入向音频少于通话时长：53.5 秒的通话只收到 49.6 秒音频，缺口
        和服务端的落后量几乎完全吻合。最可能的原因是手机侧的静音抑制 ——
        不说话时干脆不发 RTP，Asterisk 也就没有帧给我们。

        后果有两层，第二层更要命：

        1. 服务端的音频时间轴持续落后于墙钟，识别结果跟着一起晚；
        2. **被省掉的恰恰是端点检测赖以判停的那段静音** —— 它要连续 800ms
           静音才认为一句话说完，而静音被上游丢了，它就一直等不到。

        所以这里主动补：发现已送音频落后于真实经过的时间，就插入等量静音。
        """
        if self._first_audio_at is None or self._ws is None:
            return

        elapsed_ms = (time.monotonic() - self._first_audio_at) * 1000
        deficit_ms = elapsed_ms - self._sent_ms - len(self._buffer) / (
            SAMPLE_RATE * SAMPLE_WIDTH / 1000
        )
        # 留一片余量：网络抖动会让音频忽快忽慢，不留余量会把正常抖动当成缺口。
        silence = b"\x00" * self._chunk_bytes
        while deficit_ms >= UPLINK_CHUNK_MS * 2:
            previous, self._pending = self._pending, silence
            if previous is not None:
                await self._send_audio(previous, last=False)
            deficit_ms -= UPLINK_CHUNK_MS

    async def _reconnect(self) -> None:
        """服务端掐断后重建会话。

        实测服务端会在一段时间后主动关闭连接（1006）。不重连的话，那之后
        用户说什么都没人听 —— 电话还通着，但变成了聋子。
        """
        if self._reconnects >= MAX_RECONNECTS:
            log.warning("ASR 重连次数已达上限，放弃", attempts=self._reconnects)
            self._finished = True
            return

        self._reconnects += 1
        log.info("ASR 连接已断，重连", attempt=self._reconnects)
        if self._reader and not self._reader.done():
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
        # 新会话的音频时间轴从零开始，旧的去重键会误伤新句子
        self._emitted.clear()
        self._sequence = 1
        try:
            await self.connect()
        except AsrError as exc:
            log.warning("ASR 重连失败", error=str(exc))
            self._ws = None

    async def finish(self) -> None:
        """告知服务端音频送完，等它吐出最终结果。"""
        if self._finished:
            return
        self._finished = True
        if self._ws is None:
            # 连接已断且不再重连，直接收掉结果流免得消费者永远等下去
            await self._results.put(None)
            return
        # 把压着的那片和缓冲区里剩的尾巴一起作为结束包发出去
        tail = (self._pending or b"") + bytes(self._buffer)
        self._pending, self._buffer = None, bytearray()
        await self._send_audio(tail or b"\x00\x00", last=True)

    async def _send_audio(self, pcm: bytes, *, last: bool) -> None:
        assert self._ws is not None
        self._sequence += 1
        self._sent_ms += len(pcm) // (SAMPLE_RATE * SAMPLE_WIDTH // 1000)
        try:
            await self._ws.send(
                build(
                    MessageType.AUDIO_ONLY_REQUEST,
                    pcm,
                    flags=Flags.NEGATIVE_SEQUENCE if last else Flags.POSITIVE_SEQUENCE,
                    sequence=-self._sequence if last else self._sequence,
                    serialization=Serialization.NONE,
                    compression=Compression.GZIP,
                )
            )
        except websockets.ConnectionClosed:
            # 不标记 finished —— 下一次 feed 会触发重连，通话继续
            self._ws = None

    async def results(self) -> AsyncIterator[Transcript]:
        """迭代识别结果，直到会话结束。"""
        while True:
            item = await self._results.get()
            if item is None:
                return
            yield item

    async def _read_loop(self) -> None:
        assert self._ws is not None
        responses = 0
        started = time.monotonic()
        # 服务端每个响应都带 audio_info.duration：它已经消化到音频的第几毫秒。
        # 拿它和墙钟一比就知道我们的上行有没有跟上实时 —— 落后多少毫秒，
        # 识别结果就晚多少毫秒，这是延迟归因里最关键的一个数。
        last_report = started
        try:
            async for raw in self._ws:
                responses += 1
                try:
                    message = parse(raw)
                except ProtocolError as exc:
                    # 把帧头打出来。解析不了的帧多半是服务端在报错，
                    # 只记一句"无法解析"等于把线索丢了。
                    log.warning(
                        "ASR 返回无法解析的帧",
                        size=len(raw),
                        head=raw[:8].hex(" "),
                        error=str(exc),
                    )
                    continue

                if message.is_error:
                    log.warning("ASR 报错", detail=message.error_text())
                    continue

                try:
                    payload = message.json()
                except ProtocolError:
                    continue

                now = time.monotonic()
                if now - last_report >= 5.0:
                    last_report = now
                    wall_ms = (now - started) * 1000
                    server_ms = (payload.get("audio_info") or {}).get("duration", 0)
                    log.info(
                        "ASR 进度",
                        墙钟秒=round(wall_ms / 1000, 1),
                        服务端已消化秒=round(server_ms / 1000, 1),
                        落后秒=round((wall_ms - server_ms) / 1000, 1),
                        响应数=responses,
                    )

                for transcript in _extract(payload, self._emitted):
                    await self._results.put(transcript)
        except websockets.ConnectionClosed as exc:
            if exc.code not in (1000,):
                log.warning("ASR 连接异常关闭", code=exc.code, reason=exc.reason)
            # 标记待重连：下一次 feed 会重建会话
            self._ws = None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("ASR 读取循环异常")
            self._ws = None
        finally:
            # 服务端一个响应都没回过是重要信号：说明音频没被消费，
            # 而不是"识别不出内容"。两者的排查方向完全不同。
            log.info(
                "ASR 读取循环结束",
                收到响应=responses,
                已收工=self._finished,
                已上报定稿=len(self._emitted),
            )
            # 只有真正收工时才结束结果流。中途断线要留着让重连后继续 ——
            # 否则重连了也没人收结果，等于白连。
            if self._finished:
                await self._results.put(None)

    async def aclose(self) -> None:
        if self._reader and not self._reader.done():
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
        if self._ws is not None:
            with contextlib.suppress(websockets.WebSocketException, OSError):
                await self._ws.close()
            self._ws = None


def credentials_from_settings(settings) -> Credentials:
    return Credentials(
        app_id=settings.volc_app_id,
        access_token=settings.volc_access_token,
        resource_id=ASR_RESOURCE_ID,
    )
