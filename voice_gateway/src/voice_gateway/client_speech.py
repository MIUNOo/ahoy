# SPDX-License-Identifier: AGPL-3.0-only
"""手机本机播报（2026-10-21）：网关只送字，手机自己合成、自己播。

和手机本机识别（:mod:`voice_gateway.session` 的「文字模式」）是一对镜像：那边是「手机
送字上来，网关的状态机照旧」，这边是「网关送字下去，网关的状态机照旧」。

网关这一侧的**全部**播报逻辑一行不换——话筒的优先级和让位（:mod:`speech_floor`）、过时
撤回（``ReportTopic`` / ``retract`` / ``say_abort``）、汇报被打断排回去重念、按 0 / 按 3、
1/2/5 当场处理、半双工、回声兜底——换掉的只是「把一句话变成声音」那一步：

- 服务端播报：火山 TTS 合成 → :class:`~voice_gateway.audio.Player` 按 20ms 推帧 →
  「念完」= 推完最后一帧（再加对端缓冲的估计 ``playout_ends_at``）；
- 手机本机播报：发一帧 ``say {speech_id, text, priority, kind, topic?, fixed}`` →
  手机合成、播放 → 「念完」= 手机回 ``say_ack {event: "done"}``（硬件真的播完了，
  ``PlaybackTally`` 那本账判的）。

:class:`ClientSpeechPlayer` 就是那个替身：它长得像 ``Player``（``is_playing`` /
``interrupt()`` / ``play() -> PlaybackResult``），``CallSession._play_retractable`` 原样
拿它当播放器用——撤回、挂断、让位、按 0 那几条停法一条都不用另写。

**手机回的四种 ack**（``say_ack {speech_id, event, …}``）：

- ``started``：第一块音频交给了播放引擎（带 ``provider`` / ``first_audio_ms`` /
  ``fallback``）；
- ``done``：整句从硬件播完了（带 ``played_ms`` / ``cloud_chars``）；
- ``aborted``：手机自己停了（按住说话清了播放、``say_abort`` 到了）；
- ``failed``：一个字都合成不出来（系统语音也不行）。

**等不到 ack 不能把话筒吊死**：``started`` 最多等 :data:`START_TIMEOUT_SECONDS`
（等不到 = 当合成失败，汇报留着重念）；开念之后按字数给一个上限
（:func:`done_deadline_seconds`），到点当念完了、打一行 warning。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import structlog

from .audio import PlaybackResult
from .transport import SayAck
from .tts import TtsError

log = structlog.get_logger(__name__)

# 发出 ``say`` 之后多久等不到 ``started`` 就算手机没念出来。手机那头云端合成首包超时
# 是 3 秒、再退回系统语音（几十到几百毫秒），加上网络来回，10 秒绰绰有余。
START_TIMEOUT_SECONDS = 10.0
# 开念之后的上限：按字数估一个播放时长（中文正常语速一秒四五个字，最慢那档语速一秒
# 两个多字），再加一点余量。到点还没 ``done`` = ack 丢了，当念完了。
SECONDS_PER_CHAR = 0.5
DONE_SLACK_SECONDS = 6.0

# 手机报上来的合成方式（``say_ack.provider``）。
PROVIDER_SYSTEM = "system"
PROVIDER_VOLCANO = "volcano"
PROVIDER_LABELS = {
    PROVIDER_SYSTEM: "手机·系统语音",
    PROVIDER_VOLCANO: "手机·火山直连",
}

# ``say`` 帧的 kind：话筒那一档的名字（小写），见 :class:`~voice_gateway.speech_floor.SpeechPriority`。
KIND_BY_PRIORITY = {1: "recall", 2: "report", 3: "request", 4: "reply", 5: "confirm"}


def done_deadline_seconds(text: str) -> float:
    """开念之后最多等多久 ``done``。"""
    return len(text) * SECONDS_PER_CHAR + DONE_SLACK_SECONDS


# 手机回「念完」、可合成出来的音频按字数看短得离谱（2026-12-06）：多半是手机把这句的尾巴丢了——
# 长汇报的结尾（「汇报完毕」「后面还有，看屏幕吧」）就是这么没的。真机上正常一个汉字 150–220 毫秒，
# 截掉尾巴的那两句是 97 和 42 毫秒/字；英文一个字符约 66 毫秒。门槛定得保守（中英混排、代码名
# 一个字符很快），只看够长的句子——它只打一行内容无关的警告，给下一次真机核对用。
TRUNCATION_MIN_CHARS = 100
TRUNCATION_MS_PER_CHAR = {"zh": 120, "en": 30}


def looks_truncated(chars: int, played_ms: int | None, lang: str = "zh") -> bool:
    """手机报的 ``played_ms`` 对字数短得不像念完了整句。"""
    if played_ms is None or chars < TRUNCATION_MIN_CHARS:
        return False
    per_char = TRUNCATION_MS_PER_CHAR["en" if lang == "en" else "zh"]
    return played_ms < chars * per_char


class ClientTtsFailed(TtsError):
    """手机一个字都没念出来（``say_ack failed`` / 等不到 ``started``）。

    继承 :class:`~voice_gateway.tts.TtsError`：``CallSession._say_locked`` 按「合成彻底失败」
    处理——这一句返回 False，汇报不销账、交给分发器有限次重念，和火山合成失败一个待遇。
    """


@dataclass(eq=False)
class _PendingSay:
    speech_id: str
    text: str
    sent_at: float
    started: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Future | None = None
    started_ack: SayAck | None = None
    started_at: float | None = None


@dataclass
class ClientSayResult:
    """上一句在手机上念成什么样（日志、延迟汇总用）。"""

    speech_id: str
    provider: str | None = None
    first_audio_ms: int | None = None
    played_ms: int | None = None
    cloud_chars: int = 0
    fallback: str | None = None
    outcome: str = ""
    # 发出 say → 收到 started（网关这边量的，含网络来回）。
    gateway_first_ms: int | None = None


SendSay = Callable[[dict], Awaitable[None]]


class ClientSpeechPlayer:
    """``Player`` 的替身：一句话 = 一帧 ``say`` + 等手机的 ``say_ack``。

    同一时刻最多一句在念（话筒保证），晚到的、别的编号的 ack 一律只记日志。
    """

    def __init__(
        self,
        send_say: SendSay,
        *,
        start_timeout: float = START_TIMEOUT_SECONDS,
        done_deadline: Callable[[str], float] = done_deadline_seconds,
        logger=None,
    ) -> None:
        self._send_say = send_say
        self._start_timeout = start_timeout
        self._done_deadline = done_deadline
        self._log = logger or log
        self._next = 0
        self._pending: _PendingSay | None = None
        self._interrupt = asyncio.Event()
        self._playing = False
        # 最近一次发出去的那句的编号：``say_abort`` 带上它，手机只停这一句。
        self.current_id: str | None = None
        self.last: ClientSayResult | None = None
        # 和 Player 同名的几个属性，让 CallSession 里读它们的地方不用分两种写法。
        self.frames_sent = 0
        self.playout_ends_at = 0.0

    @property
    def is_playing(self) -> bool:
        return self._playing

    def playout_remaining(self) -> float:
        return 0.0

    def drop_playout(self) -> None:
        return None

    def interrupt(self) -> None:
        """停下正在等的这一句（撤回、挂断、让位、按住说话、按 0）。

        手机那头由调用方发 ``say_abort {speech_id}`` 去停（``CallSession._say_locked``
        的收尾里）；这里只是不再等它的 ack。
        """
        if self._playing:
            self._interrupt.set()

    async def play(
        self,
        text: str,
        *,
        priority: int,
        kind: str,
        topic: dict | None = None,
        fixed: bool = False,
    ) -> PlaybackResult:
        """发 ``say``、等手机念完。被 :meth:`interrupt` 打断返回 INTERRUPTED。"""
        self._next += 1
        speech_id = f"s{self._next}"
        loop = asyncio.get_running_loop()
        pending = _PendingSay(speech_id, text, sent_at=time.monotonic(), finished=loop.create_future())
        self._pending = pending
        self.current_id = speech_id
        self.last = ClientSayResult(speech_id)
        self._interrupt.clear()
        self._playing = True
        try:
            frame: dict = {
                "speech_id": speech_id,
                "text": text,
                "priority": priority,
                "kind": kind,
                "fixed": fixed,
            }
            if topic is not None:
                frame["topic"] = topic
            await self._send_say(frame)
            return await self._await_ack(pending)
        finally:
            self._playing = False
            self._interrupt.clear()
            if self._pending is pending:
                self._pending = None

    async def _await_ack(self, pending: _PendingSay) -> PlaybackResult:
        assert pending.finished is not None
        interrupted = asyncio.ensure_future(self._interrupt.wait())
        started = asyncio.ensure_future(pending.started.wait())
        try:
            # 第一段：等 started（或者直接等到 done / failed——短句可能一起到）。
            done, _ = await asyncio.wait(
                {pending.finished, interrupted, started},
                timeout=self._start_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if interrupted in done:
                return self._finish(pending, "被打断", PlaybackResult.INTERRUPTED)
            if pending.finished in done:
                return self._resolve(pending)
            if started not in done:
                assert self.last is not None
                self.last.outcome = "等不到开念"
                raise ClientTtsFailed(
                    f"手机 {self._start_timeout:.0f} 秒没开念（say {pending.speech_id}）"
                )
            # 第二段：开念了，等 done。
            limit = self._done_deadline(pending.text)
            done, _ = await asyncio.wait(
                {pending.finished, interrupted},
                timeout=limit,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if interrupted in done and not pending.finished.done():
                return self._finish(pending, "被打断", PlaybackResult.INTERRUPTED)
            if pending.finished.done():
                return self._resolve(pending)
            self._log.warning(
                "手机开念之后一直没回念完，按时长当念完了",
                speech=pending.speech_id,
                上限秒=round(limit, 1),
                字数=len(pending.text),
            )
            return self._finish(pending, "没回念完（按时长算）", PlaybackResult.COMPLETED)
        finally:
            for waiter in (interrupted, started):
                waiter.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await waiter

    def _resolve(self, pending: _PendingSay) -> PlaybackResult:
        assert pending.finished is not None
        ack: SayAck = pending.finished.result()
        if ack.event == "failed":
            assert self.last is not None
            self.last.outcome = "合成失败"
            raise ClientTtsFailed(f"手机合成失败：{ack.reason or '没说原因'}")
        if ack.event == "aborted":
            return self._finish(pending, "手机停了", PlaybackResult.INTERRUPTED)
        return self._finish(pending, "念完", PlaybackResult.COMPLETED)

    def _finish(self, pending: _PendingSay, outcome: str, result: PlaybackResult) -> PlaybackResult:
        assert self.last is not None
        self.last.outcome = outcome
        return result

    def on_ack(self, ack: SayAck) -> None:
        """手机回的 ``say_ack``。只认正在等的那一句。"""
        pending = self._pending
        if pending is None or ack.speech_id != pending.speech_id:
            self._log.debug("晚到 / 不认识的 say_ack，只记一笔", speech=ack.speech_id, 回执=ack.event)
            return
        last = self.last
        if last is not None and ack.provider:
            last.provider = ack.provider
        if last is not None and ack.fallback:
            last.fallback = ack.fallback
        if ack.event == "started":
            if pending.started.is_set():
                return
            pending.started_ack = ack
            pending.started_at = time.monotonic()
            if last is not None:
                last.first_audio_ms = ack.first_audio_ms
                last.gateway_first_ms = int((pending.started_at - pending.sent_at) * 1000)
            pending.started.set()
            return
        if ack.event in ("done", "aborted", "failed"):
            if last is not None:
                last.played_ms = ack.played_ms
                last.cloud_chars = max(0, ack.cloud_chars)
            assert pending.finished is not None
            if not pending.finished.done():
                pending.finished.set_result(ack)
            return
        self._log.warning("say_ack 的 event 不认识，忽略", 回执=ack.event[:20])
