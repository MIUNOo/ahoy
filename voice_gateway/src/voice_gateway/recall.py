# SPDX-License-Identifier: AGPL-3.0-only
"""按 3 听进度、按 0 重听（2026-10-01 第九轮）。

用户原话：「接下来要确保其他按键的功能也是正常的，即进度和重听，要考虑各种边缘
情况」。以前这两个键：

- **0 重听**念的是 ``DialogRouter._last_spoken``——路由器自己最后一句回话（「收到，
  我这就去办」），分发器念的汇报 / 请求根本不经过它；挂着请求时念全局队首那条、
  配的是电话那张完整按键表；每按一次都重新合成；念的途中请求被决定掉也念完。
- **3 进度**问的是全局 ``/status``：多会话时「正在做」可能是别的会话的活，
  ``needs_plan`` / ``needs_choice`` 不算「在等你」；按下那一刻拼好的快照排到汇报
  后面念，念的时候早过时了；连按三下合成三遍、念三遍。

这里的规则（完整的「状态 × 场景」表在决策记录第九轮）：

- **重听重的是「上一条有内容的播报」**：汇报、请求、进度——按 agent 会话记，只留
  最近一条（:class:`RecallBook`，进程内存；重启丢了就重新合成）。确认句、问候、
  「收到，我这就去办」这类不算。
- **重听不花钱**：那条播报完整念完时的音频留着，重听直接回放。
- **重听一条已经被决定掉的请求**：不原样重念（按了 1 反而会撞 409），改念一句
  「那条请求已经批准了。」这类固定句（走缓存）。
- **重听进度 = 现查一次进度**：进度是快照，原样回放可能是过时的；现查出来一字没变
  就直接回放上一次的音频（进度按分钟说，连按几次多半一字不差）。
- **进度只看当前绑定的会话**；轮到它念的那一刻才去查（``LazySpeech``）。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

import structlog

from .dialog import APP_DECISION_HELP, render_announcement
from .i18n import LANG_ZH, localize, t
from .session import DECISION_STATUSES, LazySpeech, ReportTopic, SpeechItem
from .taskclient import PendingAnnouncement, TaskClient, TaskServerError

log = structlog.get_logger(__name__)

# 固定句（全进 TTS 缓存，见 tts_cache.FIXED_PHRASES）。
# 英文（2026-11-28）不在这里换：这些句子最后都经 CallSession._say_locked 念出去，那里
# 按连接的语言换成同一条目的英文（i18n.localize）。
NOTHING_TO_REPEAT = t("nothing_to_repeat", LANG_ZH)
PROGRESS_UNREACHABLE = t("task_server_down", LANG_ZH)
REPEAT_ALLOWED = t("repeat_allowed", LANG_ZH)
REPEAT_DENIED = t("repeat_denied", LANG_ZH)
REPEAT_CHOSEN = t("repeat_chosen", LANG_ZH)
REPEAT_AUTO = t("repeat_auto", LANG_ZH)
REPEAT_CANCELLED = t("repeat_cancelled", LANG_ZH)
REPEAT_HANDLED = t("repeat_handled", LANG_ZH)

_HANDLED_PHRASES = {
    "allow": REPEAT_ALLOWED,
    "allow_always": REPEAT_ALLOWED,
    "deny": REPEAT_DENIED,
    "choice": REPEAT_CHOSEN,
    "auto": REPEAT_AUTO,
    "cancel": REPEAT_CANCELLED,
}

# 进度里「在等你」时末尾接哪句按键提示（尾巴是固定句的走缓存）。
_WAITING_HELP = {
    "confirm": APP_DECISION_HELP,
    "plan": t("help_plan_short", LANG_ZH),
    "choice": t("help_choice_short", LANG_ZH),
}

WAITING_HELP_TAILS: tuple[str, ...] = tuple(dict.fromkeys(_WAITING_HELP.values()))

# 一条留着的音频最多多大：8kHz 16bit 单声道 4 分钟 ≈ 3.8MB。再长的汇报不留音频，
# 重听时重新合成。
MAX_AUDIO_BYTES = 4 * 1024 * 1024
# 最多记几个 agent 会话的「上一条」。
MAX_SESSIONS = 32

KIND_REPORT = "report"
KIND_DECISION = "decision"
KIND_PROGRESS = "progress"


def handled_phrase(decided: str | None, status: str | None = None) -> str:
    """重听一条已经被决定掉的请求时念什么。"""
    if decided in _HANDLED_PHRASES:
        return _HANDLED_PHRASES[decided]
    if status == "cancelled":
        return REPEAT_CANCELLED
    return REPEAT_HANDLED


@dataclass(eq=False)
class Memo:
    """一个 agent 会话最近念过的那条「有内容的播报」。"""

    session_id: str
    kind: str  # report / decision / progress
    text: str
    task_id: str | None = None
    # 念的时候那个任务在什么状态（decision：needs_*；progress：running / waiting…）
    status: str | None = None
    # decision：服务端那份原稿。现查时稿子变了 = 同一个任务又挂上了一条新请求。
    announcement: str | None = None
    audio: bytes | None = None
    # 看到过的决定（allow / deny / choice / auto / cancel）。
    decided: str | None = None
    at: float = field(default_factory=time.monotonic)

    def keep_audio(self, pcm: bytes) -> None:
        if not pcm:
            return
        if len(pcm) > MAX_AUDIO_BYTES:
            log.info("这条播报太长，不留音频（重听时重新合成）", 字节=len(pcm), kind=self.kind)
            return
        self.audio = pcm


class RecallBook:
    """每个 agent 会话「上一条有内容的播报」（进程内存，按会话只留一条）。

    **进程级**而不是连接级：挂断重拨、App 重连都是新连接，用户按 0 想听的还是
    刚才那条。一个会话同时被两台设备看着时两边共用——「上一条」本来就是这个
    会话的，不是这台设备的。
    """

    def __init__(self, *, max_sessions: int = MAX_SESSIONS) -> None:
        self._memos: OrderedDict[str, Memo] = OrderedDict()
        self._max = max_sessions
        # task_id → 最近看到的决定。决定常常比「记下那条请求」来得早（请求还没轮到
        # 念就在屏幕上批了，分发器随后才认领、记 memo）：记 memo 时、重听时都来查。
        self._decisions: OrderedDict[str, str] = OrderedDict()

    def remember(self, memo: Memo) -> Memo:
        if memo.decided is None and memo.task_id is not None and memo.kind != KIND_REPORT:
            memo.decided = self._decisions.get(memo.task_id)
        self._memos[memo.session_id] = memo
        self._memos.move_to_end(memo.session_id)
        while len(self._memos) > self._max:
            self._memos.popitem(last=False)
        return memo

    def last(self, session_id: str | None) -> Memo | None:
        if not session_id:
            return None
        return self._memos.get(session_id)

    def note_decision(self, task_id: str | None, session_id: str | None, kind: str | None) -> None:
        """看到一个决定：记在说那条请求的 memo 上（重听时念「已经批准了」）。"""
        if not kind:
            return
        if task_id is not None:
            self._decisions[task_id] = kind
            self._decisions.move_to_end(task_id)
            while len(self._decisions) > 4 * self._max:
                self._decisions.popitem(last=False)
        for memo in self._memos.values():
            if memo.kind == KIND_REPORT:
                continue
            if (task_id is not None and memo.task_id == task_id) or (
                task_id is None and session_id is not None and memo.session_id == session_id
            ) or (task_id is None and session_id is None and kind == "auto"):
                memo.decided = kind

    def decision_for(self, task_id: str | None) -> str | None:
        return self._decisions.get(task_id) if task_id else None

    def clear(self) -> None:
        self._memos.clear()
        self._decisions.clear()


_BOOK = RecallBook()


def recall_book() -> RecallBook:
    return _BOOK


class KeyDesk:
    """一条 App 连接上的 3 / 0 两个键。

    ``bound``：此刻绑着哪个 agent 会话（App 的 session_open 优先，没开过就是派活时
    服务端替它选的那个）。
    """

    def __init__(
        self,
        tasks: TaskClient,
        bound: Callable[[], str | None],
        book: RecallBook | None = None,
    ) -> None:
        self._tasks = tasks
        self._bound = bound
        self.book = book if book is not None else recall_book()
        # 这条连接的语言（2026-11-28）：进度末尾的按键提示、现拼的请求稿跟着它。
        self.lang = LANG_ZH

    # ── 入口 ────────────────────────────────────────────

    def lazy(self, digit: str) -> LazySpeech | None:
        if digit == "3":
            return LazySpeech(self.progress_item)
        if digit == "0":
            return LazySpeech(self.repeat_item)
        return None

    def remember_report(self, item: PendingAnnouncement, script: str, fallback_session: str | None) -> Memo | None:
        """分发器要念一条汇报 / 请求了：记成这个会话的「上一条」（音频念完再补）。"""
        session_id = item.agent_session_id or fallback_session
        if not session_id:
            return None
        kind = KIND_DECISION if item.status in DECISION_STATUSES else KIND_REPORT
        return self.book.remember(
            Memo(
                session_id=session_id,
                kind=kind,
                text=script,
                task_id=item.task_id,
                status=item.status,
                announcement=(item.announcement or "").strip(),
            )
        )

    # ── 3 进度 ──────────────────────────────────────────

    async def progress_text(self) -> str:
        """说出口的「进度怎么样了」（语音意图 STATUS）：同一份话术，不走回放。"""
        item = await self.progress_item()
        return item.text if item is not None else ""

    async def progress_item(self) -> SpeechItem | None:
        session_id = self._bound()
        if not session_id:
            return await self._global_status()
        try:
            progress = await self._tasks.session_progress(session_id)
        except TaskServerError as exc:
            if exc.status_code == 404:
                # 老 task-server 没这个接口（或者会话没了）：退回全局的说法。
                log.warning("按会话查进度失败，退回全局 /status", agent_session=session_id, error=str(exc))
                return await self._global_status()
            log.warning("查进度失败", agent_session=session_id, error=str(exc))
            return SpeechItem(PROGRESS_UNREACHABLE, restartable=False)
        text = progress.spoken.strip()
        help_tail = _WAITING_HELP.get(progress.waiting_kind or "") if progress.state == "waiting" else None
        if help_tail:
            text = f"{text} {localize(help_tail, self.lang)}"
        if progress.state in ("idle", ""):
            # 「现在没有在做的事。」是固定句（走缓存），不算「有内容的播报」，不进重听。
            return SpeechItem(text, restartable=False)
        last = self.book.last(session_id)
        audio = (
            last.audio
            if last is not None and last.kind == KIND_PROGRESS and last.text == text
            else None
        )
        memo = self.book.remember(
            Memo(
                session_id=session_id,
                kind=KIND_PROGRESS,
                text=text,
                task_id=progress.task_id,
                status=progress.status,
                audio=audio,
            )
        )
        topic = None
        if progress.task_id and progress.state in ("running", "waiting"):
            topic = ReportTopic(
                task_id=progress.task_id,
                status=progress.status or "",
                session_id=session_id,
                kind="progress",
            )
        if audio is not None:
            log.info("进度和上一次一字不差，直接回放", agent_session=session_id)
        return SpeechItem(
            text, audio=audio, topic=topic, remember=None if audio is not None else memo.keep_audio
        )

    async def _global_status(self) -> SpeechItem:
        try:
            reply = await self._tasks.status()
        except TaskServerError as exc:
            log.warning("查全局进度失败", error=str(exc))
            return SpeechItem(PROGRESS_UNREACHABLE, restartable=False)
        return SpeechItem(reply.spoken, restartable=True)

    # ── 0 重听 ──────────────────────────────────────────

    async def repeat_item(self) -> SpeechItem | None:
        session_id = self._bound()
        memo = self.book.last(session_id)
        if memo is None:
            return await self._repeat_without_memo(session_id)
        if memo.kind == KIND_PROGRESS:
            # 进度是快照：重听 = 现查一次（一字没变就回放上次的音频，不花钱）。
            return await self.progress_item()
        if memo.kind == KIND_DECISION:
            return await self._repeat_decision(memo)
        return SpeechItem(
            memo.text,
            audio=memo.audio,
            remember=None if memo.audio is not None else memo.keep_audio,
        )

    async def _repeat_decision(self, memo: Memo) -> SpeechItem:
        """重听一条「要你批准」：还在等就原样回放（念着的途中决定了照样撤回），
        已经决定了就念一句它怎么了。"""
        assert memo.task_id is not None
        fresh_status: str | None = None
        try:
            fresh = await self._tasks.get_task(memo.task_id)
            fresh_status = fresh.status
            still = fresh.status == memo.status and (
                (fresh.announcement or "").strip() == (memo.announcement or "")
            )
        except TaskServerError as exc:
            log.warning("重听之前没查到那条请求的现状，照念", task=memo.task_id, error=str(exc))
            still = memo.decided is None
        if not still:
            decided = memo.decided or self.book.decision_for(memo.task_id)
            phrase = handled_phrase(decided, fresh_status)
            log.info("重听的那条请求已经处理了，不原样重念", task=memo.task_id, 决定=decided, 现在=fresh_status)
            return SpeechItem(phrase, restartable=False)
        topic = ReportTopic(task_id=memo.task_id, status=memo.status or "", session_id=memo.session_id)
        return SpeechItem(
            memo.text,
            audio=memo.audio,
            topic=topic,
            remember=None if memo.audio is not None else memo.keep_audio,
        )

    async def _repeat_without_memo(self, session_id: str | None) -> SpeechItem:
        """这个会话还没念过什么（或者网关重启过）：挂着请求就现拼那条，否则固定句。"""
        if session_id:
            try:
                progress = await self._tasks.session_progress(session_id)
            except TaskServerError:
                progress = None
            if progress is not None and progress.state == "waiting" and progress.task_id:
                try:
                    item = await self._tasks.get_task(progress.task_id)
                except TaskServerError:
                    item = None
                if item is not None and (item.announcement or "").strip():
                    script = render_announcement(item, confirm_help=APP_DECISION_HELP, lang=self.lang)
                    memo = self.remember_report(item, script, session_id)
                    topic = ReportTopic(task_id=item.task_id, status=item.status, session_id=session_id)
                    return SpeechItem(
                        script, topic=topic, remember=memo.keep_audio if memo is not None else None
                    )
        return SpeechItem(NOTHING_TO_REPEAT, restartable=False)
