# SPDX-License-Identifier: AGPL-3.0-only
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
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace

import structlog
import websockets
from websockets.protocol import State

from .constants import SAMPLE_RATE, SAMPLE_WIDTH
from .usage import ASR_CAP_MESSAGE, UsageLedger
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

ASR_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"
# 与控制台开通的「流式语音识别大模型 小时版」对应
ASR_RESOURCE_ID = "volc.seedasr.sauc.duration"

# 一通电话里最多重建几次会话。设上限是为了在服务端持续拒绝时不至于疯狂重试，
# 正常通话用不到一两次。
#
# **注意这道闸守的是什么**：它只在 :meth:`AsrSession._reconnect` 里起作用，
# 而 `_reconnect()` 只在 `self._ws is None`（连接**真的断了**）时才被调用。
# 服务端在一条**健康连接**上回的 ERROR_RESPONSE 帧（带内错误）压根不走这条路，
# 所以它挡不住带内错误的疯狂重试 —— 那是下面 `_note_error` 那套的职责。
# 2026-09-17 的配额事故就栽在这个缝里：日志里 371409 条 45000292，
# 而「ASR 连接已断，重连」一条都没有。
MAX_RECONNECTS = 10

# 一条 ASR 请求上连续收到多少条带内错误就放弃。
#
# 这是**兜底**，不是主判据：主判据是下面的永久/临时分类，永久错误第一条就停。
# 留这个数是因为分类表不可能穷尽火山的错误码 —— 万一某个没见过的码被判成
# 临时的又一直重复，也必须有个东西让它停下来，而不是刷满硬盘。
MAX_INBAND_ERRORS = 20

# 松手之后等服务端吐最终结果的上限。
#
# 正常情况下发完带负序列号的结束包，服务端几十到几百毫秒就把最后一句定稿
# 发回来然后关连接。等不到就别吊着 —— 上层 `_flush_ptt_after` 还有一道兜底，
# 在这儿死等只会让下一次按下说话也跟着卡住。
FINAL_RESULT_TIMEOUT = 2.0
# 服务端还没消化完的音频要多等的上限（2026-10-03 第二轮）。
#
# 真机：退出会话再进去，第一句的请求开了 4~5 秒，这期间积压的几秒音频开好后一口气
# 送过去、紧接着就发了结束包；那会儿到火山的链路正慢，2 秒里服务端一个中间结果都没
# 回，我们就把连接拆了——整句白说。现在按「送了多少 − 服务端说它消化到哪」多等，
# 最多等到这个数（下一句的请求不再堵读音频的循环，多等不吞后面的话）。
FINAL_RESULT_MAX_WAIT = 8.0
# 我们这头关连接时等对方回关闭帧的上限。websockets 默认 10 秒：真机上一条收尾的请求
# 关了 10 秒，下一句的请求跟着在后面排了 8 秒。
CLOSE_TIMEOUT = 1.0
# 预先握好手的备用连接（2026-10-03 第二轮）：**只做 WebSocket 握手、不发配置包、不送
# 一帧音频**。实测火山 v3 bigmodel_async（本机 2026-10-03，各两次）：
# - 发了配置包、不送音频：8.4 秒回 45000081（waiting next packet timeout）；
# - 只握手不发配置包：90 秒以上都不断（600 秒那次见实施记录）。
# 慢的正是握手（TLS 那几个来回，真机上 1.5~5 秒），配置包往返只要 0.4 秒。所以备用
# 连接停在「握了手、还没开请求」这一步：不计费（计费按送进去的音频时长），也不用
# 喂静音保活。放久了换一条新的（见 SPARE_MAX_AGE），绝不往里送静音。
SPARE_MAX_AGE = 60.0
# 备用连接被对面关掉时，至少挂过这么久才自己续一条（防止那头一握就关、这头一秒一握）。
SPARE_MIN_LIFE = 5.0
# 握手比这还慢的备用连接不留（2026-10-05）：扔掉、再握一次（只重握一次，第二条再慢也留）。
#
# 真机（日志 UTC 17:20）：一条握了 8.93 秒的备用连接，配置包有回执，之后 7.38 秒音频
# 一个字节都没到火山（服务端消化到 0 秒、8 秒后回 45000081），本地 `send()` 却次次成功
# ——字节进了本机内核的发送缓冲，卡在到火山的那段路上。之前两次同样形状的丢句（握手
# 4.02 / 5.03 秒、只收到配置包回执）也都是慢握手；1.4~3.5 秒的从没出过事。握手慢是
# 这条 TCP 路不好的症状，这样的连接不拿来装用户的话。
SPARE_SLOW_HANDSHAKE = 4.0
# 结束包发出后服务端一个字都没回（或回了 45000081），这句话整段用一条新连接重送的上限：
# 一句话最多重送一次，计费最多翻一倍，不会滚雪球。
MAX_RESENDS = 1
# 整段重送时每包多大：200ms。积压一口气送过去火山是吃得下的（备用连接那次 1 秒积压就这么补）。
RESEND_CHUNK_MS = 200

# 带内错误里**重试有意义**的那些。名单以外一律当永久，理由见 `is_permanent_error`。
#
# 45000081 "waiting next packet timeout, session has ended"：久不送音频包，
# 服务端把会话判结束了。这是真·临时 —— 重建一条会话接着说就好，
# 而且它正是 `session.py` 那套按住才开 ASR 请求要防的东西。
TRANSIENT_ASR_ERRORS = frozenset({45000081})
# 「服务端等不到下一个包」：说明我们以为送出去的音频，服务端那头没收到。
STARVED_ASR_ERROR = 45000081


class AsrError(Exception):
    pass


async def _discard_handshake(task: asyncio.Future) -> None:
    """撤掉一条用不上的握手：还在握就取消，已经握好就关掉。"""
    if not task.done():
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
    if task.cancelled() or task.exception() is not None:
        return
    with contextlib.suppress(Exception):
        await task.result().close()


class AsrFatalError(AsrError):
    """服务端说的这个「不行」，再试一万次也还是不行。

    配额耗尽、鉴权失败、资源 ID 不对都归这里。撞上它必须**立刻停**：
    不再发一个字节、不再重连、并且把人话送到用户眼前。
    """

    def __init__(self, code: int | None, detail: str) -> None:
        self.code = code
        self.detail = detail
        self.user_message = user_message_for(code, detail)
        super().__init__(f"[{code}] {detail}")


def is_permanent_error(code: int | None, detail: str = "") -> bool:
    """这个带内错误还值不值得再试一次。

    **拿不准就当永久**。两边的代价根本不对称：把永久错误当临时来重试，
    代价是 2026-09-17 那一晚 —— 配额烧光、37 万条日志、73MB 文件，而且系统
    看起来「在工作」其实什么都没在工作；反过来把临时错误误判成永久，代价只是
    用户重按一次说话按钮。所以这个函数的默认答案是 True。

    **哪些是有证据的**：45000081（空闲超时，代码里早有注释和实测）算临时；
    45000292（``quota exceeded for types: audio_duration_lifetime``，这次事故
    的原件）算永久。这两条踏实。

    **哪些是推断的**：火山的码看起来是 45xxxxxx 归客户端（请求本身有问题，
    重试不会变好）、55xxxxxx 归服务端（服务端自己的毛病，过会儿可能就好了）。
    这套分段是从码的形状和现有处理推的，**没有拿到官方文档确认**（官方文档站
    是 JS 渲染的，抓不到正文）。所以只把 55 段当临时，别的一律永久 ——
    推错了也只是多停一次，不会再烧出一个十小时。
    """
    text = detail.lower()
    # 文本兜底：配额这类字眼出现就是永久，哪怕换了个没见过的码。
    if "quota" in text or "exceeded" in text:
        return True
    if code is None:
        return True
    if code in TRANSIENT_ASR_ERRORS:
        return False
    # 55xxxxxx = 服务端侧，推断为可重试（见上面「哪些是推断的」）。
    if str(code).startswith("55"):
        return False
    return True


def user_message_for(code: int | None, detail: str) -> str:
    """把服务端的英文报错翻成一句能指导行动的人话。

    **这句话是给人看的，不是给 TTS 念的**。仓库里已经有一笔技术债是「英文 API
    错误被 TTS 原样念出来」（``runner.py`` 的 ``error=str(exc)`` 一路塞进播报
    稿），别让这条新错误也掉进去：它只走 ``error`` 文本帧到 App 的横幅上，
    谁都不许把 ``detail`` 交给 :meth:`CallSession.say`。
    """
    text = detail.lower()
    if "quota" in text or "exceeded" in text:
        return "语音识别的额度用完了，去火山引擎控制台看一下余额。充值之后重连就能接着用。"
    if code in (45000001, 45000002) or "auth" in text or "token" in text:
        return "语音识别没通过鉴权，检查一下火山引擎的 App ID 和 Access Token。"
    return f"语音识别服务出错了（错误码 {code}），暂时听不了。日志里有详细原因。"

def asr_provider_label(resource_id: str) -> str | None:
    """从资源 ID 推出控制台上那个服务商标注（Mac 控制台「服务状态」，2026-09-24）。

    **只认认得出的**：火山的资源 ID 里 ``seedasr`` 是豆包流式语音识别 2.0、
    ``bigasr`` 是 1.0。认不出就返回 None，控制台就不写服务商——写错比不写糟。
    """
    rid = resource_id.lower()
    if rid.startswith("volc.seedasr."):
        return "豆包 2.0"
    if rid.startswith("volc.bigasr."):
        return "豆包 1.0"
    return None


class AsrHealth:
    """这个网关进程里 ASR 最近是好是坏（Mac 控制台「服务状态」那一行）。

    **只记两件事**：最近一次拿到正常响应的时刻、最近一次永久性错误（人话 + 时刻）。
    谁更晚谁说了算——配额充上之后重新连上、识别出第一句，控制台就自己变回「正常」，
    不用重启网关。一次都没用过就是「未知」，**不装成「正常」**：App 路径空闲时
    根本不开 ASR 请求，没有证据说它好。

    进程级单例（``ASR_HEALTH``）：它回答的是「这个网关的识别还能不能用」，
    不是某一条连接的事。时刻用墙钟，因为要给人看（「14:32 出的错」）。
    """

    def __init__(self, resource_id: str = ASR_RESOURCE_ID) -> None:
        self.provider = asr_provider_label(resource_id)
        self.last_ok_at: float | None = None
        self.last_error_at: float | None = None
        self.last_error: str | None = None

    def note_ok(self, now: float | None = None) -> None:
        self.last_ok_at = time.time() if now is None else now

    def note_fatal(self, error: AsrFatalError, now: float | None = None) -> None:
        # 只存人话，不存 `detail`：这个值要原样送到控制台上给人看。
        self.last_error = error.user_message
        self.last_error_at = time.time() if now is None else now

    @property
    def state(self) -> str:
        """``ok`` / ``error`` / ``unknown``。"""
        if self.last_error_at is not None and (
            self.last_ok_at is None or self.last_ok_at < self.last_error_at
        ):
            return "error"
        if self.last_ok_at is not None:
            return "ok"
        return "unknown"

    def snapshot(self) -> dict:
        state = self.state
        return {
            "state": state,
            "provider": self.provider,
            # 只在此刻是坏的时才带上原因：已经恢复了还挂一句旧错误，
            # 控制台上就是「正常」旁边写着「额度用完了」。
            "error": self.last_error if state == "error" else None,
            "error_at": int(self.last_error_at) if state == "error" and self.last_error_at else None,
        }


ASR_HEALTH = AsrHealth()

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
    # 这条结果属于第几条 ASR 请求（``AsrSession.request_no``）。挂断时没说完、被
    # 丢掉的那一句（:meth:`AsrSession.abort_utterance`），已经在路上的结果靠它认出来
    # 一起扔掉（2026-10-01）。None = 不知道（电话路径、单测里手推的）。
    request: int | None = None

    @property
    def is_empty(self) -> bool:
        return not self.text.strip()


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
        connect_on_enter: bool = True,
        pad_uplink: bool = True,
        on_fatal: Callable[[AsrFatalError], Awaitable[None]] | None = None,
        health: AsrHealth | None = None,
        usage: UsageLedger | None = None,
        on_budget: Callable[[str], Awaitable[None]] | None = None,
        on_unconfigured: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        # 火山凭据没配（2026-11-29，云端语音是可选的）：一条连接都不开——按下说话时
        # 告诉上层一声（ws_server 接成一条 ``cloud_speech_unavailable`` 横幅，一条连接只发一次），
        # 这一句的音频照收照扔，和被花费上限挡下的那一句同一个走法。
        self._configured = bool(getattr(credentials, "configured", True))
        self._on_unconfigured = on_unconfigured
        # 用量账本（2026-09-28）：每送出一片音频记一笔秒数；按下说话前问一句
        # 「今天还能不能花」。None = 不记也不拦（电话路径和单测）。
        self._usage = usage
        # 超了上限时给用户一句人话的出口（ws_server 接成 error 帧）。
        self._on_budget = on_budget
        # 这一句被上限挡下了：feed() 不许再偷偷把请求开出来。
        self._budget_blocked = False
        # 进 `async with` 就连不连。
        #
        # 电话路径是 True：接通那一刻音频就开始流，会话本来就该在。
        # App 路径传 False —— 空闲时**根本不该有 ASR 请求存在**，那正是这次
        # 配额事故的病根（连着就烧）。那边靠 `begin_utterance()` 在按下说话
        # 时才把请求开出来。
        self._connect_on_enter = connect_on_enter
        # 要不要按墙钟给上行补静音，见 :meth:`_catch_up`。
        self._pad_uplink = pad_uplink
        self._on_fatal = on_fatal
        # 控制台「语音识别 正常/异常」的记账处。默认记在进程级那一份上。
        self._health = health if health is not None else ASR_HEALTH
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
        # 这条请求是**我们自己收掉的**（松手了、空闲了），不是被服务端掐断的。
        # 两者都表现为 `_ws is None`，但善后完全不同：前者下次按下重新开一条，
        # 不算重连；后者才该走 `_reconnect()` 并计入 MAX_RECONNECTS。
        #
        # 初值跟着 `connect_on_enter` 走，**不能一律 True**：电话路径进门就连，
        # 它那个 `_ws is None` 只可能是「被掐断了」，判成 idle 的话重连上限就
        # 永远不会生效（这条被 test_gives_up_after_too_many_attempts 钉着）。
        self._idle = not connect_on_enter
        # 这一次按住说话里连开请求失败了几次。和 `_reconnects` 分开计：
        # 那个管「一通电话里修断线」，这个管「这一句话开不出请求」，
        # 每次按下清零，免得按十次说话就把重连额度用光。
        self._open_failures = 0
        # 撞上永久性错误后钉在这儿，谁再想发/重连都被它挡住。
        self.fatal: AsrFatalError | None = None
        # 每个错误码见过几次，用来降噪：同一个码只在第一次打一行，
        # 剩下的攒成一个数收尾时报。2026-09-17 那晚同一条报错刷了 37 万行。
        self._error_counts: dict[int | None, int] = {}
        self._inband_errors = 0
        # 第几条 ASR 请求（每次 begin_utterance 开新的一条加一）。识别结果带着它
        # （``Transcript.request``），上层据此认出属于被丢掉那一句的结果。
        self.request_no = 0
        # 已经发出去的最大请求号（含 reserve_request 预订、还没开出来的）。
        self._reserved_no = 0
        # 服务端说它消化到了这条请求音频的第几毫秒（响应里的 audio_info.duration）。
        self._server_ms = 0
        # 备用连接（见 SPARE_MAX_AGE）：握手任务、握好的连接、握好的时刻。
        self._spare_keeper: asyncio.Task | None = None
        self._spare_job: asyncio.Task | None = None
        self._spare: websockets.ClientConnection | None = None
        self._spare_at = 0.0
        # 备用连接过期时要不要自己再握一条（持续通话里 = True；按住说话只在「预计要用」
        # 的时刻握，过期就扔）。
        self.keep_warm = False
        # 这条请求**真正写进连接**的音频（send() 成功的那些片），按顺序。服务端没收到时
        # 拿它整段重送（见 :meth:`_resend_utterance`）。随请求清空。
        self._sent_audio = bytearray()
        # 服务端回了 45000081（等不到下一个包）：我们以为送了，它那头没收到。
        self._starved = asyncio.Event()
        # 这条请求已经整段重送过几次（上限 MAX_RESENDS）。
        self._resends = 0
        # 发音频失败的次数（整个会话累计，诊断用）：失败不再悄悄吞掉。
        self.send_failures = 0

    async def __aenter__(self) -> AsrSession:
        if self._connect_on_enter:
            await self.connect()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    @property
    def configured(self) -> bool:
        """火山凭据配齐了没有。False = 这个会话一条火山连接都不会开。"""
        return self._configured

    async def connect(self, *, use_spare: bool = True) -> None:
        if not self._configured:
            # 兜底：上面几道门（begin_utterance / prewarm）已经拦了，谁绕过来都不许握手。
            raise AsrError("未配置火山凭据（VOLC_APP_ID / VOLC_ACCESS_TOKEN），云端识别关着")
        request_id = str(uuid.uuid4())
        headers = self._creds.headers(request_id, connect_id=str(uuid.uuid4()))
        log.debug("连接 ASR", request_id=request_id)
        started = time.monotonic()
        try:
            ws, how = await self._acquire(headers, use_spare=use_spare)
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
            raise AsrError(f"连接 ASR 失败：{exc}") from exc
        self._ws = ws
        spare = ws if how.startswith("备用") else None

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
        request = build(
            MessageType.FULL_CLIENT_REQUEST,
            json_payload(config),
            flags=Flags.POSITIVE_SEQUENCE,
            sequence=self._sequence,
            serialization=Serialization.JSON,
            compression=Compression.GZIP,
        )
        try:
            await self._ws.send(request)
        except (OSError, websockets.WebSocketException) as exc:
            if spare is None:
                raise AsrError(f"连接 ASR 失败：{exc}") from exc
            # 备用连接看着是开的、其实已经被那头关了：当场新握一条，这一句照常。
            log.info("备用 ASR 连接已失效，当场新握一条", error=str(exc))
            with contextlib.suppress(Exception):
                await self._ws.close()
            self._ws = None
            spare = None
            try:
                self._ws = await asyncio.wait_for(
                    self._handshake(headers), self._connect_timeout
                )
                await self._ws.send(request)
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc2:
                self._ws = None
                raise AsrError(f"连接 ASR 失败：{exc2}") from exc2
        # 用时（2026-10-03）：真机那天建一条请求要 3~8 秒，持续通话读音频的循环全程等着它，
        # 之后积压的音频一口气过门——没有这个数，日志里看起来像门在乱开乱关。
        log.info(
            "ASR 会话已建立",
            end_window_ms=self._end_window_size_ms,
            请求号=self.request_no or None,
            用时秒=round(time.monotonic() - started, 2),
            用了备用连接=spare is not None,
            连接=how,
        )
        self._server_ms = 0
        # 连上了就不再是「闲着」的状态。
        self._idle = False
        self._inband_errors = 0
        self._reader = asyncio.create_task(self._read_loop(), name="asr-reader")

    async def _handshake(self, headers: dict) -> websockets.ClientConnection:
        return await websockets.connect(
            ASR_URL, additional_headers=headers, max_size=None, close_timeout=CLOSE_TIMEOUT
        )

    # ── 备用连接（2026-10-03 第二轮，见 SPARE_MAX_AGE）────────────

    def prewarm(self, reason: str) -> None:
        """预计马上要用（进了会话页 / 通话开始 / 一句刚收尾）：先把下一条的手握好。

        只握手：不发配置包、不送音频，不花钱、不会被 45000081 判超时。已经有一条
        握好的 / 正在握，什么都不做。花费上限到了、撞过永久错误，也不握。
        """
        if self._finished or self.fatal is not None or not self._configured:
            return
        if self._usage is not None and self._usage.asr_blocked():
            return
        if self._spare is not None:
            return
        job = self._spare_job
        if job is not None and not job.done():
            return
        keeper = self._spare_keeper
        if keeper is not None and not keeper.done():
            # 上一条备用连接已经被拿去用了、守着它的任务还在睡：换一个新的守。
            keeper.cancel()
        self._spare_keeper = asyncio.create_task(self._keep_spare(reason), name="asr-spare")

    async def _keep_spare(self, reason: str) -> None:
        rehandshaked = False
        while True:
            started = time.monotonic()
            job = asyncio.create_task(self._spare_handshake(), name="asr-spare-handshake")
            self._spare_job = job
            try:
                ws = await asyncio.shield(job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # 握不上就算了：真要开请求时照常现握，不在这儿重试刷屏。
                log.info("备用 ASR 连接没握上，用时再现握", 原因=reason, error=str(exc))
                return
            took = time.monotonic() - started
            log.info(
                "备用 ASR 连接握好了（只握手，不开请求、不送音频）",
                原因=reason,
                用时秒=round(took, 2),
            )
            if took > SPARE_SLOW_HANDSHAKE and not rehandshaked and self._spare is ws:
                # 见 SPARE_SLOW_HANDSHAKE：握得这么慢的连接，真机上装进去的话没到火山。
                rehandshaked = True
                self._spare = None
                with contextlib.suppress(Exception):
                    await ws.close()
                log.warning(
                    "备用 ASR 连接握得太慢，这条路不可信，扔掉重握一次",
                    用时秒=round(took, 2),
                    上限秒=SPARE_SLOW_HANDSHAKE,
                )
                reason = "上一条握得太慢，重握"
                continue
            held_from = time.monotonic()
            closed_by_peer = await self._hold_spare(ws)
            if self._spare is not ws:
                return  # 被拿去用了
            self._spare = None
            with contextlib.suppress(Exception):
                await ws.close()
            held = round(time.monotonic() - held_from, 1)
            if not self.keep_warm or self._finished or self.fatal is not None:
                log.info(
                    "备用 ASR 连接扔掉（不送静音保活，用时再握）",
                    原因="被对面关了" if closed_by_peer else "放久了",
                    放了秒=held,
                )
                return
            if closed_by_peer and held < SPARE_MIN_LIFE:
                # 刚握好就被关：那头不让挂，别在这儿一秒一次地握。
                log.info("备用 ASR 连接刚握好就被对面关了，不再续", 放了秒=held)
                return
            reason = "被对面关了，换一条新的" if closed_by_peer else "放久了，换一条新的"

    async def _hold_spare(self, ws) -> bool:
        """守着备用连接，到 SPARE_MAX_AGE 或者被对面关掉为止。返回「是不是被对面关的」。"""
        wait_closed = getattr(ws, "wait_closed", None)
        if not callable(wait_closed):
            await asyncio.sleep(SPARE_MAX_AGE)
            return False
        closed = asyncio.ensure_future(wait_closed())
        try:
            done, _ = await asyncio.wait({closed}, timeout=SPARE_MAX_AGE)
            return bool(done)
        finally:
            if not closed.done():
                closed.cancel()

    async def _spare_handshake(self) -> websockets.ClientConnection:
        headers = self._creds.headers(str(uuid.uuid4()), connect_id=str(uuid.uuid4()))
        ws = await asyncio.wait_for(self._handshake(headers), self._connect_timeout)
        self._spare, self._spare_at = ws, time.monotonic()
        return ws

    async def _acquire(
        self, headers: dict, *, use_spare: bool = True
    ) -> tuple[websockets.ClientConnection, str]:
        """拿一条握好手的连接来开请求。返回（连接，怎么来的）。

        - 有握好的备用连接：直接用。
        - 备用连接**正在握**（2026-10-05）：不再干等它——当场另握一条，两条谁先握好用谁。
          真机那条备用连接握了 8.93 秒，握手慢本身就是这条路不好的症状（见
          SPARE_SLOW_HANDSHAKE）；平时现握 1.4~2 秒。备用连接先好就用它、把新握的那条撤掉；
          新握的先好就用新的，备用连接握完照旧留着当下一句的备用（太慢的会被换掉）。多握
          一次只是一次握手，不花钱。
        - 没有：现握。
        """
        if use_spare:
            ws = await self._take_ready_spare()
            if ws is not None:
                return ws, "备用连接"
            job = self._spare_job
            if job is not None and not job.done():
                return await self._race_spare(job, headers)
        ws = await asyncio.wait_for(self._handshake(headers), self._connect_timeout)
        return ws, "新握"

    async def _race_spare(
        self, job: asyncio.Task, headers: dict
    ) -> tuple[websockets.ClientConnection, str]:
        fresh = asyncio.ensure_future(
            asyncio.wait_for(self._handshake(headers), self._connect_timeout)
        )
        spare_done = asyncio.ensure_future(asyncio.shield(job))
        pending = {fresh, spare_done}
        deadline = time.monotonic() + self._connect_timeout
        try:
            while pending:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                done, pending = await asyncio.wait(
                    pending, timeout=left, return_when=asyncio.FIRST_COMPLETED
                )
                if spare_done in done and not spare_done.cancelled() and spare_done.exception() is None:
                    ws = await self._take_ready_spare()
                    if ws is not None:
                        await _discard_handshake(fresh)
                        log.info("备用连接正在握，等到它先握好了，用它")
                        return ws, "备用连接（等它握完）"
                if fresh in done:
                    if fresh.exception() is None:
                        log.info("备用连接还在握，另握的一条先好了，用新的（备用连接握完留给下一句）")
                        return fresh.result(), "新握（没等备用连接）"
                    if not pending or spare_done not in pending:
                        raise fresh.exception()
        finally:
            spare_done.cancel()  # 只撤「等」，不撤备用连接本身的握手（shield）
            if not fresh.done():
                await _discard_handshake(fresh)
        if fresh.done() and not fresh.cancelled() and fresh.exception() is not None:
            raise fresh.exception()
        raise asyncio.TimeoutError("备用连接和新握的都没在超时内握好")

    async def _take_ready_spare(self) -> websockets.ClientConnection | None:
        """有握好、还能用的备用连接就拿走；没有返回 None（不等正在握的）。"""
        ws, self._spare = self._spare, None
        if ws is None:
            return None
        age = time.monotonic() - self._spare_at
        if age > SPARE_MAX_AGE or getattr(ws, "state", State.OPEN) is not State.OPEN:
            with contextlib.suppress(Exception):
                await ws.close()
            return None
        return ws

    async def _drop_spare(self) -> None:
        for task in (self._spare_keeper, self._spare_job):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._spare_keeper = self._spare_job = None
        ws, self._spare = self._spare, None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    async def feed(self, pcm: bytes) -> None:
        """送一段音频。会话已结束时静默忽略。

        入向是 20ms 的 AudioSocket 帧，这里攒到 :data:`UPLINK_CHUNK_MS` 再发。
        实际发出的还是上一片 —— 当前这片被压下来，以便在 :meth:`finish` 时
        用它承载结束标志（空载荷的结束包会被服务端判为异常）。
        """
        if self._finished or not pcm:
            return
        if not self._configured:
            # 云端识别没配（2026-11-29）：一字节都不攒、不送。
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
                if self._budget_blocked:
                    # 被花费上限挡下的这一句：丢，别在这里把请求补开出来。
                    continue
                # 自己收掉的就重新开一条（不算重连，不消耗 MAX_RECONNECTS）；
                # 被服务端掐断的才走重连那条路。
                if self._idle:
                    await self._open("续上一条 ASR 请求")
                else:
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
        # App/WS 路径关掉它（``pad_uplink=False``）。上面那段病历说的是
        # **老 SIP 链路**：手机侧静音抑制 → 不说话就不发 RTP → Asterisk 没帧
        # 给我们 → 服务端时间轴落后。App 这条路压根不是这个形状：麦克风 tap
        # 只要按着就一直出样本，20ms 一帧原样送，没有谁会把静音省掉。在那条
        # 路上补齐就是纯粹的浪费 —— 按墙钟往 ASR 灌静音，而每一毫秒都是钱。
        # 这是这次配额事故的第二个静音来源，和 session 那个保活各烧各的。
        if not self._pad_uplink:
            return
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

    # ── 一次「按住说话」= 一条 ASR 请求 ──────────────────

    def reserve_request(self) -> int:
        """先把下一条请求的号要下来，请求本身稍后（后台）再开（2026-10-03 第二轮）。

        上层不再等请求开好才接着读音频：开请求放到后台，这一句的请求号却得当场知道
        （挂断时没说完要按号丢弃、续句要按号替换）。
        """
        self._reserved_no = max(self._reserved_no, self.request_no) + 1
        return self._reserved_no

    async def begin_utterance(self, request: int | None = None) -> None:
        """用户按下说话：把 ASR 请求开出来。

        **这是止血的那一刀**。在这之前，ASR 会话跟着 WS 连接活一辈子，空闲期
        靠 `session.py` 的保活按 1:1 往里喂静音 —— App 只要连着就在烧钱，一条
        连接一天能烧掉十几个小时的音频时长（2026-09-17 实测 45236 秒）。现在
        空闲时**根本没有 ASR 请求**：不需要保活，自然也就没有可烧的东西。

        顺带把 45000081（空闲太久被服务端判会话结束）这个老 bug 从根上消掉 ——
        不存在的会话不会超时。按下到说出第一个字之间只有一次建连，代价是每句
        多一次握手，换掉的是整条空闲期的账单。
        """
        if self._finished or self.fatal is not None:
            return
        if self._ws is not None:
            # 上一条还开着（松手收尾还没跑完，或者用户连着按了两下）。
            return
        if request is None:
            request = self.reserve_request()
        self.request_no = request
        self._budget_blocked = False
        if not self._configured:
            # 云端识别没配：不开请求，这一句之后 feed() 也不许补开（借花费上限那面旗）。
            self._budget_blocked = True
            log.info("未配置火山凭据，这一句不送云端识别", 请求号=request)
            if self._on_unconfigured is not None:
                try:
                    await self._on_unconfigured()
                except Exception:
                    log.exception("云端识别未配置的回调失败")
            return
        if self._usage is not None and self._usage.asr_blocked():
            # 花费上限：新的付费调用一律不开。这一句之后 feed() 也不许补开。
            self._budget_blocked = True
            log.warning(
                "今日语音识别用量已到上限，这一句不送识别",
                上限秒=self._usage.asr_cap_seconds,
            )
            if self._on_budget is not None:
                try:
                    await self._on_budget(ASR_CAP_MESSAGE)
                except Exception:
                    log.exception("用量上限回调失败")
            return
        self._open_failures = 0
        await self._open("按下说话")

    async def end_utterance(self) -> None:
        """用户松手：把这条 ASR 请求收干净，但**不结束整个结果流**。

        和 :meth:`finish` 的区别是关键的一条：`finish()` 是「这通电话完了」，
        它会往结果队列里放 None 把消费者收掉；这里只是「这句说完了」，消费者
        还要接着听下一句，所以绝不能放 None。

        发的是带负序列号的结束包 —— 服务端收到就立刻把最后一句定稿吐回来，
        不用再等 end_window 那 800ms 静音。这正是那笔技术债说的「每句省约
        800ms」。
        """
        if self._ws is None:
            self._idle = True
            return
        # 压着的那片和缓冲区的尾巴一起当结束包。空载荷的结束包会被服务端判异常，
        # 所以至少给两个字节（见 `_pending` 的说明）。
        tail = (self._pending or b"") + bytes(self._buffer)
        self._pending, self._buffer = None, bytearray()
        tail = tail or b"\x00\x00"
        sent_tail = False
        with contextlib.suppress(websockets.WebSocketException, OSError):
            sent_tail = await self._send_audio(tail, last=True)
        # 等读循环自己结束：服务端发完最终结果就关连接。等的是「结果到齐」，
        # 不是一个拍脑袋的定时器。等不到也不能一直吊着，上层还有兜底。
        await self._await_final()
        if self._audio_lost() and self._resends < MAX_RESENDS:
            await self._resend_utterance(b"" if sent_tail else tail)
        await self._teardown()
        self._reset_connection_state()
        self._idle = True

    async def _await_final(self) -> None:
        """发完结束包后等读循环收完；服务端回了 45000081（等不到包）就不必再等。"""
        reader = self._reader
        if reader is None or reader.done():
            self._check_delivery()
            return
        wait = self.final_wait_seconds()
        waited_from = time.monotonic()
        starved = asyncio.ensure_future(self._starved.wait())
        try:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                await asyncio.wait({reader, starved}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
        finally:
            starved.cancel()
        if self._reader is not None and not self._reader.done():
            log.warning(
                "等定稿超时，收掉这条请求" if not self._starved.is_set()
                else "服务端说等不到音频包（45000081），不再等定稿",
                请求号=self.request_no or None,
                等了秒=round(time.monotonic() - waited_from, 2),
                送进去秒=round(self._sent_ms / 1000, 2),
                服务端消化到秒=round(self._server_ms / 1000, 2),
            )
        self._check_delivery()

    def _audio_lost(self) -> bool:
        """本地真写进去了音频，服务端却一点没收到。

        两种证据，有一个就算：服务端回了 45000081（等不到下一个包）；或者结束包发出去、
        等满了时限，服务端既没关连接、也没报过它消化到了哪（``_server_ms == 0``）、
        一句定稿都没有——收到过结束包的服务端一定会回定稿并关连接。
        """
        if self._sent_ms <= 0 or self._emitted:
            return False
        if self._starved.is_set():
            return True
        reader = self._reader
        return reader is not None and not reader.done() and self._server_ms == 0

    def _check_delivery(self) -> None:
        """收尾自检：本地记着送出去了，服务端却一秒都没消化——大声说出来。"""
        if self._sent_ms > 0 and self._server_ms == 0 and not self._emitted:
            log.warning(
                f"音频没送到火山：本地记 {self._sent_ms / 1000:.2f} 秒，服务端收到 0",
                请求号=self.request_no or None,
                服务端报过等不到包=self._starved.is_set(),
                已重送=self._resends,
            )

    async def _resend_utterance(self, unsent_tail: bytes = b"") -> None:
        """这句话服务端没收到：用一条**新握的**连接把整段重送一次（2026-10-05）。

        音频还在本地（``_sent_audio`` 是真写进连接的那些片）。不用备用连接——上一条
        就是看着好好的连接；也不在这里循环重试：一句话最多重送 MAX_RESENDS 次。重送的
        音频照常记账（服务端这次是真收到了），所以这一句最多计两遍费，不会失控。
        """
        if self._finished or self.fatal is not None:
            return
        if self._usage is not None and self._usage.asr_blocked():
            log.warning("音频没送到火山，但今日识别用量已到上限，这一句不重送")
            return
        audio = bytes(self._sent_audio) + unsent_tail
        if not audio:
            return
        resends = self._resends + 1
        log.warning(
            "音频没送到火山，用一条新连接把这句整段重送一次",
            请求号=self.request_no or None,
            秒=round(len(audio) / (SAMPLE_RATE * SAMPLE_WIDTH), 2),
            第几次=resends,
        )
        await self._teardown()
        self._reset_connection_state()
        self._resends = resends
        try:
            await self.connect(use_spare=False)
        except AsrError as exc:
            log.warning("整段重送开不出新连接，这一句放弃", error=str(exc))
            self._ws = None
            return
        step = SAMPLE_RATE * SAMPLE_WIDTH * RESEND_CHUNK_MS // 1000
        pieces = [audio[i : i + step] for i in range(0, len(audio), step)]
        for index, piece in enumerate(pieces):
            if self._ws is None:
                return
            if not await self._send_audio(piece, last=index == len(pieces) - 1):
                return
        await self._await_final()

    def final_wait_seconds(self) -> float:
        """发完结束包之后最多等多久（见 FINAL_RESULT_MAX_WAIT）。

        平时服务端紧跟着上行，落后不到半秒，等的还是那 2 秒；请求开得慢、积压的音频
        刚一口气送过去时，服务端还没消化完的那几秒照数多等。
        """
        behind = max(0.0, (self._sent_ms - self._server_ms) / 1000)
        return min(FINAL_RESULT_MAX_WAIT, FINAL_RESULT_TIMEOUT + behind)

    async def abort_utterance(self) -> None:
        """这一句作废（挂断时没说完，2026-10-01）：**不发结束包**，直接关掉这条请求。

        和 :meth:`end_utterance` 的区别：那边要服务端把最后一句定稿吐回来，这边恰恰
        不要——半句话（「删掉这个……」）定了稿派出去，agent 只能猜着执行。

        - 压着的那片和缓冲区里的尾巴**不发**：没送出去的不花钱，用量账本只记
          已经送出去的秒数（``_send_audio`` 发一片记一片，这里不用补账）。
        - 不发空的结束包、不开新请求：不会换回 ``fail to resample`` 那类报错。
        - 先停读循环再关连接：这条请求之后的结果一条都不会再进队列；已经在
          队列里的由上层按 ``Transcript.request`` 扔掉。
        """
        self._pending, self._buffer = None, bytearray()
        self._budget_blocked = False
        await self._teardown()
        self._reset_connection_state()
        self._idle = True

    async def _open(self, reason: str) -> None:
        """开一条新的 ASR 请求。

        和 :meth:`_reconnect` 的区别：这是我们**主动**开的，不是在修一条断掉的
        连接，所以不计入 MAX_RECONNECTS —— 否则按十次说话按钮就把重连额度用光了。
        """
        if self._finished or self.fatal is not None:
            return
        if self._open_failures >= MAX_RECONNECTS:
            # 这一句已经试够了。不标 `_finished` —— 下次按下还可以从头再来，
            # 但这一句不能在 `feed()` 里一片一片地无限重试下去。
            return
        self._reset_connection_state()
        try:
            await self.connect()
        except AsrError as exc:
            self._open_failures += 1
            log.warning(
                "ASR 开请求失败", 原因=reason, 第几次=self._open_failures, error=str(exc)
            )
            self._ws = None
            return
        self._open_failures = 0

    def _reset_connection_state(self) -> None:
        """把「一条 ASR 请求」的连接级状态清干净。

        每条请求的音频时间轴都从 0 开始：序列号要重来、去重键留着会误伤新句子
        （新句子的 start/end 也从 0 数）、补齐用的基准时刻也得重置。漏掉任何
        一样，下一句话都会错得很安静。

        **不碰 `_buffer` / `_pending`**：`feed()` 中途触发重开时，那两个里装的
        是用户刚说的话，清掉就是把音频吞了。
        """
        self._sequence = 1
        self._emitted.clear()
        self._first_audio_at = None
        self._sent_ms = 0
        self._server_ms = 0
        self._sent_audio = bytearray()
        self._starved.clear()
        self._resends = 0

    async def _teardown(self) -> None:
        """停读循环、关连接。不动 `_finished`，所以结果流还能接着用。"""
        if self._reader is not None and not self._reader.done():
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader
        self._reader = None
        if self._ws is not None:
            with contextlib.suppress(websockets.WebSocketException, OSError):
                await self._ws.close()
            self._ws = None

    # ── 带内错误 ────────────────────────────────────────

    def _note_error(self, message) -> bool:
        """记一条带内错误，并回答「这条请求还要不要继续」。

        **这里就是 2026-09-17 那个洞**。原来这儿是 `log.warning` + `continue`：
        服务端在一条**健康**连接上一条条回「配额没了」，我们一条条记下来、然后
        接着把下一片音频送过去，来回刷了十个多小时 —— 371409 行日志、73MB。
        MAX_RECONNECTS 那道闸全程没参与：它守的是 `_reconnect()`，而连接压根
        没断过，一次重连都没发生。闸必须挂在**这条**路上。
        """
        code = message.error_code
        detail = message.error_text()
        self._inband_errors += 1
        seen = self._error_counts.get(code, 0) + 1
        self._error_counts[code] = seen

        if is_permanent_error(code, detail):
            self.fatal = AsrFatalError(code, detail)
            self._health.note_fatal(self.fatal)
            # error 不是 warning：这条链路已经彻底停了，得有人去处理。
            log.error(
                "ASR 永久性错误，立刻停止识别",
                detail=detail,
                人话=self.fatal.user_message,
            )
            self._finished = True
            return True

        if code == STARVED_ASR_ERROR:
            # 服务端等不到下一个包：我们这边以为送出去了的音频，它那头没收到（或者确实
            # 久没送）。收尾时据此判断要不要整段重送（见 end_utterance）。
            self._starved.set()
        # 临时错误只在第一次打一行，重复的攒着收尾时报一个数 —— 降噪的全部秘诀。
        if seen == 1:
            log.warning("ASR 报错（判为临时，继续）", detail=detail)
        if self._inband_errors >= MAX_INBAND_ERRORS:
            # 分类表不可能穷尽火山的错误码。万一某个没见过的码被判成临时的
            # 又一直重复，这道兜底让它停下来，而不是刷满硬盘。
            self.fatal = AsrFatalError(code, detail)
            self._health.note_fatal(self.fatal)
            log.error(
                "ASR 带内错误太多，停止识别", 条数=self._inband_errors, detail=detail
            )
            self._finished = True
            return True
        return False

    async def _announce_fatal(self) -> None:
        """把永久错误捅到上层去，好让它变成用户屏幕上的一条横幅。

        埋在日志里等于没有 —— 用户看到的只会是「按住说话没反应」。
        """
        if self._on_fatal is None or self.fatal is None:
            return
        try:
            await self._on_fatal(self.fatal)
        except Exception:
            log.exception("ASR 永久错误回调失败")

    async def _reconnect(self) -> None:
        """服务端掐断后重建会话。

        实测服务端会在一段时间后主动关闭连接（1006）。不重连的话，那之后
        用户说什么都没人听 —— 电话还通着，但变成了聋子。
        """
        if self.fatal is not None:
            # 永久性错误之后不许再连。再连也是同一个「不行」。
            return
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
        self._sent_audio = bytearray()
        self._starved.clear()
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
        await self._drop_spare()
        if self._ws is None:
            # 连接已断且不再重连，直接收掉结果流免得消费者永远等下去
            await self._results.put(None)
            return
        # 把压着的那片和缓冲区里剩的尾巴一起作为结束包发出去
        tail = (self._pending or b"") + bytes(self._buffer)
        self._pending, self._buffer = None, bytearray()
        await self._send_audio(tail or b"\x00\x00", last=True)

    async def _send_audio(self, pcm: bytes, *, last: bool) -> bool:
        """往当前这条连接写一片音频。返回「真写进去了没有」。

        **记账以写成功为准**（2026-10-05）：送进去秒（``_sent_ms``）、用量账本、整段重送
        用的那份音频，都只在 ``send()`` 返回之后才记。以前序号和秒数在 send 之前就加上了，
        连接断了也照记。写失败打 warning（不再悄悄吞掉），连接标成断了，下一片走重连。

        注意 ``send()`` 成功只说明字节进了本机的发送缓冲，不说明到了火山——那一层靠
        :meth:`end_utterance` 收尾时的自检（本地送了、服务端一秒都没消化）兜。
        """
        ws = self._ws
        assert ws is not None
        sequence = self._sequence + 1
        try:
            await ws.send(
                build(
                    MessageType.AUDIO_ONLY_REQUEST,
                    pcm,
                    flags=Flags.NEGATIVE_SEQUENCE if last else Flags.POSITIVE_SEQUENCE,
                    sequence=-sequence if last else sequence,
                    serialization=Serialization.NONE,
                    compression=Compression.GZIP,
                )
            )
        except (websockets.ConnectionClosed, OSError) as exc:
            # 不标记 finished —— 下一次 feed 会触发重连，通话继续
            self.send_failures += 1
            log.warning(
                "ASR 音频没写进连接（这片不记账，连接按断了处理）",
                请求号=self.request_no or None,
                这片秒=round(len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH), 2),
                结束包=last,
                已送秒=round(self._sent_ms / 1000, 2),
                error=repr(exc),
            )
            if self._ws is ws:
                self._ws = None
            return False
        self._sequence = sequence
        self._sent_ms += len(pcm) // (SAMPLE_RATE * SAMPLE_WIDTH // 1000)
        self._sent_audio.extend(pcm)
        if self._usage is not None:
            # 真送出去了才记账：计费按的是服务端收到的音频时长。
            self._usage.add_asr_seconds(len(pcm) / (SAMPLE_RATE * SAMPLE_WIDTH))
        return True

    async def results(self) -> AsyncIterator[Transcript]:
        """迭代识别结果，直到会话结束。"""
        while True:
            item = await self._results.get()
            if item is None:
                return
            yield item

    async def _read_loop(self) -> None:
        assert self._ws is not None
        # 这条连接是第几条请求的（中途重连仍算同一条）。
        request = self.request_no or None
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
                    if self._note_error(message):
                        await self._announce_fatal()
                        break
                    continue

                try:
                    payload = message.json()
                except ProtocolError:
                    continue

                # 服务端正常回话了：识别这条路此刻是通的。
                self._health.note_ok()
                duration = (payload.get("audio_info") or {}).get("duration")
                if isinstance(duration, (int, float)):
                    self._server_ms = max(self._server_ms, int(duration))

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
                    await self._results.put(replace(transcript, request=request))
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
                # 降噪之后重复的报错不再逐条打，这个数是它们唯一的去处。
                报错条数=self._inband_errors,
            )
            # 只有真正收工时才结束结果流。中途断线要留着让重连后继续 ——
            # 否则重连了也没人收结果，等于白连。
            if self._finished:
                await self._results.put(None)

    async def aclose(self) -> None:
        await self._drop_spare()
        await self._teardown()


def credentials_from_settings(settings) -> Credentials:
    return Credentials(
        app_id=settings.volc_app_id,
        access_token=settings.volc_access_token,
        resource_id=ASR_RESOURCE_ID,
    )
