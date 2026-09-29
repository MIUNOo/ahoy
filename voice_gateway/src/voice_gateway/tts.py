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

# 扔掉一条连接时，关闭握手最多等多久（2026-09-29 第七轮）。websockets 默认 10 秒：
# 服务端还在往外推上一句的音频时，它不会马上回关闭帧，``close()`` 就干等满
# 10 秒——常驻日志里撤回之后那两次「首包 10.6 秒」就是这 10 秒（352 帧当场读到、
# 当场判失败，然后卡在关旧连接上）。现在关旧连接放到后台做，这个值只管后台
# 那条关闭最多拖多久，不再挡下一句。
CLOSE_TIMEOUT_SECONDS = 1.0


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
        # 这条连接上开着、还没收到 SessionFinished 的那次合成：(连接, session_id)。
        # 它不是 None 而又没人在读，就说明那次合成被中途放弃了（撤回、按住打断），
        # 服务端还在往这条连接上推那句话剩下的音频——下一句绝不能再用它。
        self._open_session: tuple[object, str] | None = None
        # 后台关闭中的旧连接（留引用，免得任务被回收）。
        self._closing: set[asyncio.Task] = set()
        # 因为「中途放弃」扔掉过几条连接（测试和日志用）。
        self.abandoned = 0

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
        self._drop_connection()

    def _drop_connection(self, ws: object | None = None) -> None:
        """把连接从客户端上摘下来，**立刻返回**，关闭放到后台（2026-09-29 第七轮）。

        以前是 ``await ws.close()``：服务端正推着上一句的音频时不回关闭帧，
        这一等就是 websockets 默认的 10 秒，下一句的首包跟着晚 10 秒。摘下来之后
        下一句马上新连，旧连接在后台最多再拖 :data:`CLOSE_TIMEOUT_SECONDS`。

        ``ws`` 给了就只在它还是当前连接时才摘——晚到的旧生成器收尾不许误伤
        下一句已经换上的新连接。
        """
        if ws is not None and self._ws is not ws:
            return
        old, self._ws = self._ws, None
        self._open_session = None
        if old is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _abort_transport(old)
            return
        task = loop.create_task(_close_quietly(old), name="tts-close")
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _abandon_if_dirty(self, why: str) -> None:
        """上一次合成没收到 SessionFinished 就没人读了：这条连接脏了，扔掉。"""
        if self._open_session is None:
            return
        ws, session_id = self._open_session
        self._open_session = None
        if self._ws is not ws:
            return
        self.abandoned += 1
        log.info("合成被中途放弃，扔掉这条 TTS 连接（下一句新连）", 原因=why, session=session_id[:8])
        self._drop_connection(ws)

    async def connect(self) -> None:
        request_id = str(uuid.uuid4())
        headers = self._creds.headers(request_id, connect_id=str(uuid.uuid4()))
        log.debug("连接 TTS", request_id=request_id, voice=self._voice)

        try:
            self._ws = await asyncio.wait_for(
                websockets.connect(
                    TTS_URL,
                    additional_headers=headers,
                    max_size=None,
                    close_timeout=CLOSE_TIMEOUT_SECONDS,
                ),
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

        # 上一句被中途放弃、它的生成器还没来得及收尾（Python 把没关掉的异步生成器
        # 交给事件循环稍后再关）：这里先把脏连接扔掉，别让这一句的握手读到
        # 上一句的残帧。
        self._abandon_if_dirty("上一句没念完就不要了")
        attempt = 0
        while True:
            try:
                if self._ws is None:
                    await self.connect()
                # aclosing：这一层被关掉时，里面那层**当场**跟着收尾（扔脏连接），
                # 不等垃圾回收哪天想起它来。
                async with contextlib.aclosing(self._synthesize_once(text)) as once:
                    async for chunk in once:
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
        # 从 StartSession 发出去那一刻起，这条连接上就挂着这次合成；收到
        # SessionFinished 才算干净。中途没人读了（撤回 / 按住打断 / 上层异常），
        # 下面的 finally 会把连接扔掉。
        ws = self._ws
        self._open_session = (ws, session_id)
        mine = (ws, session_id)
        try:
            async with contextlib.aclosing(self._run_session(text, session_id, params)) as run:
                async for chunk in run:
                    yield chunk
        except (GeneratorExit, asyncio.CancelledError):
            # 上层不要了（撤回、按住打断、播放被取消）：那句话剩下的音频还在
            # 路上。扔掉连接，残帧跟着旧连接一起走，下一句新连。
            if self._open_session == mine:
                self._abandon_if_dirty("这一句没收完就停了")
            raise
        except BaseException:
            # 出错了（断线、超时、服务端报错）：连接同样不干净，上层的重试会新连。
            if self._open_session == mine:
                self._drop_connection(ws)
            raise
        else:
            if self._open_session == mine:
                self._open_session = None

    async def _run_session(
        self, text: str, session_id: str, params: dict
    ) -> AsyncIterator[bytes]:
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
            async for chunk in self._stream_audio():  # 无需收尾的纯读循环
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
        self._open_session = None


async def _close_quietly(ws) -> None:
    """后台关掉一条不要了的连接：关闭握手最多等一会儿，等不到就硬断。"""
    try:
        await asyncio.wait_for(ws.close(), CLOSE_TIMEOUT_SECONDS + 0.5)
    except Exception:
        _abort_transport(ws)


def _abort_transport(ws) -> None:
    transport = getattr(ws, "transport", None)
    if transport is not None:
        with contextlib.suppress(Exception):
            transport.abort()


def credentials_from_settings(settings) -> Credentials:
    return Credentials(
        app_id=settings.volc_app_id,
        access_token=settings.volc_access_token,
        resource_id=TTS_RESOURCE_ID,
    )
