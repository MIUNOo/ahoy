# SPDX-License-Identifier: AGPL-3.0-only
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
import time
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
# 豆包语音合成 2.0（2026-10-03）。和 2026-09-22 的 ASR 一样：1.0 的
# ``volc.service_type.10029``（= ``seed-tts-1.0``）那份**账号级终身试用额度**烧光了
# （``45000292 quota exceeded for types: text_words_lifetime``），新建的应用开通的
# 2.0 是独立的另一份。同一个 App ID、同一对凭据、同一个端点，换资源 id + 换音色。
#
# **资源 id 和音色必须同一代**：2.0 资源配 1.0 音色（``*_moon_bigtts``）被拒
# ``55000000 resource ID is mismatched with speaker related resource``。所以资源 id
# 按音色推（见 :func:`resource_id_for_voice`），不单独配。
TTS_RESOURCE_ID = "seed-tts-2.0"
TTS_RESOURCE_ID_V1 = "volc.service_type.10029"
# 「小何 2.0」：和原来的「湾湾小何」（1.0）同一个声音的 2.0 版。
DEFAULT_VOICE = "zh_female_xiaohe_uranus_bigtts"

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


class TtsFatalError(TtsError):
    """服务端说的这个「不行」，过一会儿再试也还是不行（2026-10-03）。

    额度用完（``45000292 quota exceeded``）、鉴权不过、资源没开通。和 ASR 的
    :class:`~voice_gateway.asr.AsrFatalError` 同一个道理：**不重试**——以前它被当成
    普通合成失败，每条汇报重念三遍、三遍都白打一次火山，然后静默放弃。现在撞上就
    记进 :class:`TtsHealth`，这一句只出文字，App 收到一条人话横幅。
    """

    def __init__(self, code: int | None, detail: str) -> None:
        self.code = code
        self.detail = detail
        self.user_message = tts_user_message_for(code, detail)
        super().__init__(f"[{code}] {detail}")


class TtsSuspended(TtsFatalError):
    """刚撞过永久错误、还在冷静期：这一句不去打火山，直接当「合成不了」。

    不往 :class:`TtsHealth` 里再记一笔——记了就会把冷静期无限往后推，永远不再试。
    """

    def __init__(self, health: TtsHealth) -> None:
        self.code = None
        self.detail = "语音合成刚撞过永久性错误，冷静期内不再去合成"
        self.user_message = health.last_error or tts_user_message_for(None, "quota")
        Exception.__init__(self, self.detail)


class TtsNotConfigured(TtsFatalError):
    """火山凭据没配（2026-11-29，云端语音是可选的）：这一句不合成，一条连接都不开。

    走 :class:`TtsFatalError` 那条路，上层的处理一行不用改——``CallSession`` 当「只出文字」
    （文字已经随 ``say_start`` 到了 App，汇报照常销账、不重念），``CachedTts`` 把它交给
    ``on_fatal``（ws_server 那边接成一条 ``cloud_speech_unavailable`` 横幅）。
    **不记进** :class:`TtsHealth`：这不是「合成坏了」，是没开。
    """

    def __init__(self) -> None:
        self.code = None
        self.detail = "未配置火山凭据（VOLC_APP_ID / VOLC_ACCESS_TOKEN），云端合成关着"
        self.user_message = "这台 Mac 没有配置云端语音（火山引擎），文字照常显示。"
        Exception.__init__(self, self.detail)


TTS_QUOTA_MESSAGE = "语音合成的额度用完了，去火山引擎控制台看一下。文字在 App 里能看到。"
TTS_AUTH_MESSAGE = (
    "语音合成没通过鉴权（或者这个资源没开通），检查一下火山引擎的 App ID、"
    "Access Token 和语音合成的开通情况。文字在 App 里能看到。"
)
# 握手阶段被这些 HTTP 状态码拒：凭据不对、资源没开通。实测给没开通的资源 id
# （``volc.service_type.10048``）握手是 403。
_AUTH_HTTP_STATUSES = frozenset({401, 403})


def is_permanent_tts_error(code: int | None, detail: str = "") -> bool:
    """这条 TTS 报错是不是「再试也没用」的那种。

    和 ASR 的 :func:`~voice_gateway.asr.is_permanent_error` 不同，这里**只认有把握
    的**：配额字眼、鉴权字眼。别的服务端拒绝（音色不对、参数不对）照旧是普通
    :class:`TtsError`——TtsClient 本来就不重试它们，交给汇报那层有限次重念，
    不会烧出一个十小时；而误判成永久的代价是整个网关的合成停十分钟。
    """
    text = detail.lower()
    if "quota" in text or "exceeded" in text:
        return True
    if any(word in text for word in ("unauthorized", "authenticat", "access denied", "invalid token")):
        return True
    return False


def tts_user_message_for(code: int | None, detail: str) -> str:
    """给 App 横幅的人话。**不念**——TTS 都坏了，念不出来。"""
    text = detail.lower()
    if "quota" in text or "exceeded" in text:
        return TTS_QUOTA_MESSAGE
    return TTS_AUTH_MESSAGE


def resource_id_for_voice(voice: str) -> str:
    """音色是哪一代，就用哪一代的资源 id（见 :data:`TTS_RESOURCE_ID` 的注释）。

    2.0 的预置音色带 ``_uranus_`` 或以 ``saturn_`` 开头；1.0 的带 ``_moon_`` /
    ``_mars_``。认不出的按 2.0——现在开通着的是它。
    """
    v = voice.lower()
    if "_uranus_" in v or v.startswith("saturn_"):
        return TTS_RESOURCE_ID
    if "_moon_" in v or "_mars_" in v:
        return TTS_RESOURCE_ID_V1
    return TTS_RESOURCE_ID


def tts_provider_label(resource_id: str) -> str | None:
    rid = resource_id.lower()
    if rid in ("seed-tts-2.0", "seed-icl-2.0"):
        return "豆包 2.0"
    if rid in ("seed-tts-1.0", "volc.service_type.10029", "volc.service_type.10048"):
        return "豆包 1.0"
    return None


# 撞上永久错误之后，多久内不再去合成。到点放一句过去试试：额度充上了就自己恢复
# （控制台跟着变回「正常」），没充就再记一笔、再等这么久。网关重启也会清掉。
TTS_RETRY_AFTER_SECONDS = 600.0


class TtsHealth:
    """这个网关进程里语音合成最近是好是坏（Mac 控制台「服务状态」那一行；2026-10-03）。

    和 :class:`~voice_gateway.asr.AsrHealth` 同一套：最近一次合成成功的时刻、最近
    一次永久性错误（人话 + 时刻），谁更晚谁说了算。多一件事：:meth:`suspended`
    ——永久错误之后 :data:`TTS_RETRY_AFTER_SECONDS` 内不再去打火山，免得每条汇报
    都换一次一样的报错。

    进程级单例 ``TTS_HEALTH`` 由网关显式传给 :class:`TtsClient`（不传就不记、不拦，
    单测之间不会互相串）。
    """

    def __init__(
        self,
        resource_id: str = TTS_RESOURCE_ID,
        *,
        retry_after: float = TTS_RETRY_AFTER_SECONDS,
    ) -> None:
        self.provider = tts_provider_label(resource_id)
        self.retry_after = retry_after
        self.last_ok_at: float | None = None
        self.last_error_at: float | None = None
        self.last_error: str | None = None

    def set_resource(self, resource_id: str) -> None:
        self.provider = tts_provider_label(resource_id)

    def note_ok(self, now: float | None = None) -> None:
        self.last_ok_at = time.time() if now is None else now

    def note_fatal(self, error: TtsFatalError, now: float | None = None) -> None:
        self.last_error = error.user_message
        self.last_error_at = time.time() if now is None else now

    @property
    def state(self) -> str:
        if self.last_error_at is not None and (
            self.last_ok_at is None or self.last_ok_at < self.last_error_at
        ):
            return "error"
        if self.last_ok_at is not None:
            return "ok"
        return "unknown"

    def suspended(self, now: float | None = None) -> bool:
        if self.state != "error" or self.last_error_at is None:
            return False
        now = time.time() if now is None else now
        return now - self.last_error_at < self.retry_after

    def snapshot(self) -> dict:
        state = self.state
        return {
            "state": state,
            "provider": self.provider,
            "error": self.last_error if state == "error" else None,
            "error_at": int(self.last_error_at) if state == "error" and self.last_error_at else None,
        }


TTS_HEALTH = TtsHealth()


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
        health: TtsHealth | None = None,
        connect_on_enter: bool = True,
    ) -> None:
        # ``async with`` 时先连上（省下第一句的握手）。手机本机播报的连接（2026-10-21）
        # 传 False：一句都不在网关合成，就一条火山连接都不开；切回火山时第一句再连。
        self._connect_on_enter = connect_on_enter
        # 永久错误的记录与冷静期（2026-10-03）。None = 不记、不拦。
        self._health = health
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
        if self._connect_on_enter and self.configured:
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

    @property
    def configured(self) -> bool:
        """火山凭据配齐了没有。False = 一句都不合成、一条连接都不开。"""
        return bool(getattr(self._creds, "configured", True))

    async def connect(self) -> None:
        if not self.configured:
            raise TtsNotConfigured()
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
        except websockets.InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in _AUTH_HTTP_STATUSES:
                # 凭据不对 / 资源没开通：重连一百次也是 403。
                raise self._fatal(None, f"HTTP {status} unauthorized: {exc}") from exc
            raise TtsUnavailable(f"连接 TTS 失败：{exc}") from exc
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
        if not self.configured:
            # 云端合成没配（2026-11-29）：不去握手，当场说「合成不了」。
            raise TtsNotConfigured()
        if self._health is not None and self._health.suspended():
            # 刚撞过额度用完 / 鉴权失败：冷静期内不去打火山（见 TtsHealth）。
            raise TtsSuspended(self._health)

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
                raise self._server_error(message)

            if message.type == MessageType.AUDIO_ONLY_RESPONSE and message.payload:
                yield message.payload
            elif message.event == TtsEvent.TTS_SENTENCE_END:
                # **不能在这里返回。** 服务端是逐句合成的，多句文本会有多个
                # SentenceEnd；在第一个就收工，播报永远只念第一句 —— 表现为
                # "汇报说到一半就没了"。只有 SessionFinished 才是真的念完。
                yield SENTENCE_BOUNDARY
            elif message.event == TtsEvent.SESSION_FINISHED:
                if self._health is not None:
                    self._health.note_ok()
                return
            elif message.event == TtsEvent.SESSION_FAILED:
                detail = message.error_text() or repr(message.payload[:200])
                if is_permanent_tts_error(message.error_code, detail):
                    raise self._fatal(message.error_code, detail)
                raise TtsError(f"TTS 会话失败：{detail}")

    def _server_error(self, message) -> TtsError:
        """服务端的错误帧 → 永久的（记进健康状态）或普通的 TtsError。"""
        detail = message.error_text()
        if is_permanent_tts_error(message.error_code, detail):
            return self._fatal(message.error_code, detail)
        return TtsError(f"TTS 报错：{detail}")

    def _fatal(self, code: int | None, detail: str) -> TtsFatalError:
        error = TtsFatalError(code, detail)
        if self._health is not None:
            self._health.note_fatal(error)
        log.error("语音合成永久性错误，冷静期内不再合成", detail=detail[:200], 人话=error.user_message)
        return error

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
            raise self._server_error(message)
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
    resource_id = resource_id_for_voice(settings.volc_tts_voice_type)
    # 控制台那一行的服务商标注跟着实际用的资源 id 走。
    TTS_HEALTH.set_resource(resource_id)
    return Credentials(
        app_id=settings.volc_app_id,
        access_token=settings.volc_access_token,
        resource_id=resource_id,
    )
