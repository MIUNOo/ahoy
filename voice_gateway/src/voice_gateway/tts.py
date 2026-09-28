"""火山引擎流式语音合成客户端。

用双向流式接口（``/api/v3/tts/bidirection``）。它本来是为「大模型边生成文本、
边合成语音」设计的，我们并不需要那个能力 —— 播报稿是 ``claude -p`` 跑完后
一次性拿到的。选它的实际理由是：这套接口的连接可以复用，一次握手之后每句话
只需开一个轻量 session，省掉了每次合成都重新建连的几百毫秒。

音频按 8kHz PCM 请求，与电话链路一致，拿到就能直接推给 AudioSocket，
中间不需要任何转换。

事件流（已用 ``scripts/probe_volc.py`` 对真实服务验证）::

    StartConnection(1)  → ConnectionStarted(50)
    StartSession(100)   → SessionStarted(150)
    TaskRequest(200)    → SentenceStart(350) → 音频帧… → SentenceEnd(351)
    FinishSession(102)  → SessionFinished(152)
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator

import structlog
import websockets

from .constants import SAMPLE_RATE
from .usage import UsageLedger
from .volc_protocol import (
    Compression,
    Credentials,
    Flags,
    MessageType,
    ProtocolError,
    TtsEvent,
    build,
    json_payload,
    parse,
)

log = structlog.get_logger(__name__)

TTS_URL = "wss://openspeech.bytedance.com/api/v3/tts/bidirection"
# 与控制台开通的「语音合成大模型 字符版」对应
TTS_RESOURCE_ID = "volc.service_type.10029"
DEFAULT_VOICE = "zh_female_wanwanxiaohe_moon_bigtts"

NAMESPACE = "BidirectionalTTS"

# 句子边界的内部标记。用一个独一无二的对象而不是空字节串，是为了让
# "一句念完了" 和 "这一片没有音频" 能区分开。
SENTENCE_BOUNDARY = b"\x00__sentence__\x00"

# 一句话最多重连几次。连接偶尔会被服务端掐掉，重来一次基本就好；
# 无限重试则会把整通电话吊在一句话上，还不如让上层知道念不出来。
MAX_RECONNECTS = 2


class TtsError(Exception):
    pass


class TtsUnavailable(TtsError):
    """连接层面的故障：连不上、断了、等超时。

    和它对立的是服务端明确拒绝（音色没开通、参数不对）。这两类必须分开：
    重连只能治前者，对后者重试纯属浪费时间 —— 同样的请求重来一遍还是会被拒。
    """


class TtsClient:
    """可复用连接的语音合成客户端。

    一次 :meth:`connect` 之后可以多次 :meth:`synthesize`，每句话开一个 session。
    """

    def __init__(
        self,
        credentials: Credentials,
        *,
        voice: str = DEFAULT_VOICE,
        speed_ratio: float = 1.0,
        uid: str = "speech2agent",
        connect_timeout: float = 10.0,
        response_timeout: float = 6.0,
        usage: UsageLedger | None = None,
    ) -> None:
        # 用量账本（2026-09-28）：每开一次合成记一笔字数。None = 不记。
        self._usage = usage
        self._creds = credentials
        self._voice = voice
        self._speed_ratio = speed_ratio
        self._uid = uid
        self._connect_timeout = connect_timeout
        self._response_timeout = response_timeout
        self._ws: websockets.ClientConnection | None = None

    async def __aenter__(self) -> TtsClient:
        await self.connect()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    @property
    def voice(self) -> str:
        return self._voice

    @property
    def speed_ratio(self) -> float:
        return self._speed_ratio

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    async def _discard_connection(self) -> None:
        """扔掉废掉的连接。

        出错后把它留着是之前那个 bug 的关键一环：一次断线之后，这通电话
        剩下的每一次开口都会继续失败，用户听到的是"汇报中途结束、之后
        再没声音"。置空之后下一次合成会自己重连。
        """
        ws, self._ws = self._ws, None
        if ws is None:
            return
        with contextlib.suppress(Exception):
            await ws.close()

    async def connect(self) -> None:
        request_id = str(uuid.uuid4())
        headers = self._creds.headers(request_id, connect_id=str(uuid.uuid4()))
        log.debug("连接 TTS", request_id=request_id, voice=self._voice)

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(TTS_URL, additional_headers=headers, max_size=None),
                self._connect_timeout,
            )
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
            raise TtsUnavailable(f"连接 TTS 失败：{exc}") from exc

        await self._send_event(TtsEvent.START_CONNECTION, {})
        message = await self._expect_event({TtsEvent.CONNECTION_STARTED})
        if message.event == TtsEvent.CONNECTION_FAILED:
            raise TtsError(f"TTS 建立连接被拒：{message.payload[:200]!r}")

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        """合成一句话，流式产出 8kHz PCM，断线自动重连重试。

        流式产出而不是攒齐再返回，是为了让播放能尽早开始 —— 电话里几百毫秒的
        静默都很明显。

        **为什么要在这一层重试**：上层 :meth:`CallSession.say` 会把异常吞掉只
        记一行日志，所以任何失败在用户耳朵里都是"话说到一半没了"。播报稿是
        一次性拿到的，重念一遍不会丢内容 —— 宁可让接缝处重复几个字，也不能
        让用户听不到后半段。
        """
        if not text.strip():
            return

        attempt = 0
        while True:
            try:
                if self._ws is None:
                    await self.connect()
                async for chunk in self._synthesize_once(text):
                    yield chunk
                return
            except TtsUnavailable as exc:
                await self._discard_connection()
                attempt += 1
                if attempt > MAX_RECONNECTS:
                    raise
                log.warning(
                    "合成失败，重连后重念这一段",
                    第几次=attempt,
                    chars=len(text),
                    error=str(exc),
                )

    async def _synthesize_once(self, text: str) -> AsyncIterator[bytes]:
        session_id = str(uuid.uuid4())
        params = {
            "speaker": self._voice,
            "audio_params": {
                "format": "pcm",
                "sample_rate": SAMPLE_RATE,
                "speech_rate": self._speed_ratio,
            },
        }

        await self._send_event(
            TtsEvent.START_SESSION,
            {
                "user": {"uid": self._uid},
                "event": int(TtsEvent.START_SESSION),
                "namespace": NAMESPACE,
                "req_params": params,
            },
            session_id=session_id,
        )
        await self._expect_event({TtsEvent.SESSION_STARTED})

        if self._usage is not None:
            # 文本交出去的这一刻记账：火山按提交合成的字数计费，重连重念的
            # 那一遍同样计费，所以每次开合成都记，不是每句只记一次。
            self._usage.add_tts_chars(len(text))
        await self._send_event(
            TtsEvent.TASK_REQUEST,
            {
                "user": {"uid": self._uid},
                "event": int(TtsEvent.TASK_REQUEST),
                "namespace": NAMESPACE,
                "req_params": {**params, "text": text},
            },
            session_id=session_id,
        )

        # 文本已经全给了，立刻告诉服务端不会再有输入。
        #
        # 这一步必须在收音频**之前**做。双向流式接口的设计是"边生成边合成"，
        # 不发 FinishSession 它就会一直等着后续文本，永远不发 SessionFinished，
        # 我们也就无从知道什么时候算念完了。
        await self._send_event(
            TtsEvent.FINISH_SESSION,
            {
                "user": {"uid": self._uid},
                "event": int(TtsEvent.FINISH_SESSION),
                "namespace": NAMESPACE,
            },
            session_id=session_id,
        )

        total = 0
        sentences = 0
        try:
            async for chunk in self._stream_audio():
                if chunk is SENTENCE_BOUNDARY:
                    sentences += 1
                    continue
                total += len(chunk)
                yield chunk
        finally:
            log.debug(
                "合成完成", chars=len(text), audio_bytes=total, sentences=sentences
            )

    async def _stream_audio(self) -> AsyncIterator[bytes]:
        assert self._ws is not None
        while True:
            try:
                raw = await asyncio.wait_for(self._ws.recv(), self._response_timeout)
            except asyncio.TimeoutError as exc:
                raise TtsUnavailable("等待合成音频超时") from exc
            except websockets.ConnectionClosed as exc:
                raise TtsUnavailable(f"合成过程中连接关闭：{exc}") from exc

            try:
                message = parse(raw)
            except ProtocolError as exc:
                # 帧头原样打出来：解析不了的帧往往正是服务端在报错，
                # 静默跳过等于把唯一的线索丢掉。
                raise TtsError(
                    f"TTS 返回无法解析的帧（{len(raw)} 字节，头 {raw[:8].hex(' ')}）：{exc}"
                ) from exc

            if message.is_error:
                raise TtsError(f"TTS 报错：{message.error_text()}")

            if message.type == MessageType.AUDIO_ONLY_RESPONSE and message.payload:
                yield message.payload
            elif message.event == TtsEvent.TTS_SENTENCE_END:
                # **不能在这里返回。** 服务端是逐句合成的，多句文本会有多个
                # SentenceEnd；在第一个就收工，播报永远只念第一句 —— 表现为
                # "汇报说到一半就没了"。只有 SessionFinished 才是真的念完。
                yield SENTENCE_BOUNDARY
            elif message.event == TtsEvent.SESSION_FINISHED:
                return
            elif message.event == TtsEvent.SESSION_FAILED:
                raise TtsError(f"TTS 会话失败：{message.error_text() or message.payload[:200]!r}")

    async def _send_event(
        self, event: TtsEvent, payload: dict, *, session_id: str | None = None
    ) -> None:
        assert self._ws is not None
        frame = build(
            MessageType.FULL_CLIENT_REQUEST,
            json_payload(payload),
            flags=Flags.WITH_EVENT,
            event=int(event),
            session_id=session_id,
            compression=Compression.GZIP,
        )
        try:
            await self._ws.send(frame)
        except (websockets.ConnectionClosed, OSError) as exc:
            # 不裹一层的话这里抛的是原始 websockets 异常，synthesize 的重试
            # 只认 TtsUnavailable，会直接漏过去变成一次静默截断。
            raise TtsUnavailable(f"发送 {event.name} 时连接已断：{exc}") from exc

    async def _expect_event(self, expected: set[TtsEvent]):
        assert self._ws is not None
        try:
            raw = await asyncio.wait_for(self._ws.recv(), self._response_timeout)
        except asyncio.TimeoutError as exc:
            raise TtsUnavailable(f"等待事件 {expected} 超时") from exc
        except websockets.ConnectionClosed as exc:
            raise TtsUnavailable(f"等待事件时连接关闭：{exc}") from exc

        message = parse(raw)
        if message.is_error:
            raise TtsError(f"TTS 报错：{message.payload[:200]!r}")
        if message.event not in {int(e) for e in expected}:
            # 连接层面的故障，不是服务端拒绝：一个 websocket 要念很多句，上一句
            # 若提前收工（播放被打断、上层抛异常），剩下的音频帧还留在 socket 里，
            # 下一句的握手就先读到它。归成不可重试的 TtsError 的话，这一段一个字
            # 都念不出来 —— 实测日志 ``期待 {SESSION_STARTED}，实际收到事件 352``
            # （352 = TTS_RESPONSE）就是这么来的。扔掉重连即可。
            raise TtsUnavailable(f"期待 {expected}，实际收到事件 {message.event}")
        return message

    async def aclose(self) -> None:
        if self._ws is None:
            return
        with contextlib.suppress(Exception):
            await self._send_event(TtsEvent.FINISH_CONNECTION, {})
        with contextlib.suppress(websockets.WebSocketException, OSError):
            await self._ws.close()
        self._ws = None


def credentials_from_settings(settings) -> Credentials:
    return Credentials(
        app_id=settings.volc_app_id,
        access_token=settings.volc_access_token,
        resource_id=TTS_RESOURCE_ID,
    )
