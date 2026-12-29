# SPDX-License-Identifier: AGPL-3.0-only
"""播报分发：任务有结果了，挑一条通道把它送到用户那里。

轮询 task-server 的待播报队列，对每条播报按顺序试各条
:class:`~voice_gateway.notifier.Notifier`：**响铃（WS 直推 + 真推送目标，同一轮）→ Bark
兜底（只在没有登记推送的手机时）→ SIP 回拨**。谁先接下（返回 True）就停，本轮结束。

**为什么用轮询而不是让 task-server 回调网关**：方向反过来会让 task-server
需要知道网关的地址、需要处理网关不在线时的重试和积压。轮询则把状态都留在
task-server 的 SQLite 里，网关随时重启都不会丢播报，代价只是最多晚一个周期。
M6 之后这条理由更强了：**两个网关进程**（launchd 的 SIP 网关和 ws_server）
同时在轮询同一个队列，服务端不必知道有几个消费者。

**两个进程怎么不抢同一条播报**：靠 task-server 的认领接口
（``POST /announcements/{id}/claim``，租约式）。选它而不是复用
``announce-attempted``，是因为记账挡不住这件事——两个进程会在同一轮里各自
拉到完整队列，然后**同时**记账、同时通知，用户的手机响两次。租约则是
先到先得：一个进程拿到之后另一个本轮直接跳过；租约到期（默认 90 秒，比
120 秒的冷却短）自动轮转，所以 App 离线时 SIP 进程下一轮就能接手，
不会把任务锁死在某个进程里。没配 ``owner`` 时完全不认领——单进程部署
（M6 之前的形态）行为一字不变。

**持续通话里抢占**（2026-09-28 晚，真机「汇报没在通话里念、后来又打进来」）：
用户就在 App 的通话上时，SIP 进程照样在轮询、照样先一步认领，然后去拨一个
根本没注册的分机（``Allocation failed``）——租约 90 秒，这 90 秒里 App 这边
认领不到，结果要么晚一分半才念、要么通话已经挂了只好改成来电。所以
``preempt`` 返回真的时候（``ws_server`` 接的是「有连接正在持续通话」）认领带
``preempt``，把别人的租约直接拿过来。

**被事件叫醒**（2026-09-29）：除了每 3 秒一轮，``poke()`` 能让它立刻再看一轮
（ws_server 在 task 事件说「有汇报该念了」时戳它）。通话里念完一条接着念下一条，
中间不再干等一个轮询周期。

**冷却按「任务 × 状态」记**：同一个任务先念过一次「要你批准」、接着做完了，
「做完了」是新的一条播报，不该被上一条的 120 秒冷却挡住（真机上正是这样
晚了两分钟，给了 SIP 进程抢走它的机会）。

**合成彻底失败的汇报重念**（2026-09-29 第七轮）：通道念的时候 TTS 重连重试都
失败了（:class:`~voice_gateway.notifier.ReportSpeechFailed`），这条汇报**不销账**，
按 :data:`SPEECH_RETRY_DELAYS` 退避后重新认领、再念；次数用完就放弃：销账（文字在
transcript 里本来就有）并交给 ``on_speech_give_up`` 给 App 发一条横幅。退避用
自己的时刻表，不走 120 秒冷却——用户就在电话上等着，两分钟太久；也不转 Bark。
重念前走的还是完整的一轮：重新拉队列（任务状态变了、稿子换了就不再是这一条）、
重新认领、``play_report`` 开念前再 GET 一次（「要你批准」已经决定了就按过时不念）。

**有人正在看这个会话就不响**（2026-10-05，红点「显示过就算读过」）：汇报（做完了 /
出错了）所属的会话此刻正开在某台设备的前台会话页上（``deferred`` 返回真），这条就
先不认领、不响铃、不推 Bark——文字就在用户眼前，App 显示出来后会发 ``reports_seen``
把它记成已读，它自己就从队列里消失了。没人在看了（切后台、离开会话页、断线）再按
普通规则走。「要你批准」不受影响（看过不算处理）；**有连接正在持续通话时也不受影响**
（汇报照常当场念）。

**念到一半挂断的汇报留给下一通电话**（2026-09-30 问题 2）：持续通话里念着汇报，
用户按了挂断（:class:`~voice_gateway.notifier.ReportCutByHangup`）。没听完不能销账；
可也不能像合成失败那样 5 秒后重念——那时他不在通话里，重念就是一通来电响起来，
正好撞上他紧跟着的重拨。所以留着：冷却期内**只要有连接进入持续通话**（重拨进来，
ws_server 会戳醒分发器）就当场从头念这一条，不看冷却；一直没人打进来，冷却过了
照常走响铃 / Bark。

**一通电话管住整个队列**（2026-12-29）：以前每条汇报各响各的，三件事没人接就是一串铃。

- 一轮铃没人接 / 被拒，那段时间里在等的每一条都算响过一次、一起进冷却（:meth:`_share_round`）。
  之后新来的「要你批准」不在里面，照常马上响。
- 接起来之后在同一通里一条接一条念：有人在通话里时不看冷却，念完一条马上看下一条；没得念了
  通知 ``on_drained``（ws_server 据此请手机收线）。
- 念到一半挂断：剩下的和那一条一起留着，之后还是一通电话。

**按了「稍后」**（2026-12-29）：做完 / 出错的那条不再响铃（记在 task-server，重启也算数），
也不推 Bark，手机上留一条通知；仍算没读过。「要你批准」照旧再响：agent 在等。

**不再响的也还会念**：响满次数的、按过「稍后」的，用户进了通话（自己打进来，或者接了别的一通）
就念，每通最多补 :data:`MAX_BACKLOG_PER_CALL` 条汇报，新的先念。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

import structlog

from .notifier import (
    MAX_ANNOUNCE_ATTEMPTS,
    Notifier,
    ReportCutByHangup,
    ReportSpeechFailed,
    ReportYielded,
)
from .speech_policy import APPROVAL, DONE, ERROR, report_category
from .taskclient import PendingAnnouncement, TaskClient, TaskServerError

log = structlog.get_logger(__name__)

POLL_INTERVAL_SECONDS = 3.0

# 同一个任务两次通知之间的最短间隔。用户没接、占线、App 退到后台都会让这次
# 送达失败，而任务在被成功播报前会一直留在待播报队列里 —— 没有冷却就会变成
# 每 3 秒骚扰一次。
RETRY_COOLDOWN_SECONDS = 120.0

# 认领的租约时长。要盖得住一次完整的响铃等待（WsNotifier 默认等 60 秒），
# 又要短于冷却，好让另一个进程在本进程放弃后能接手。
CLAIM_TTL_SECONDS = 90.0

# 汇报合成彻底失败后隔多久重念（2026-09-29 第七轮）。每一次「失败」本身已经是
# TtsClient 重连两次之后的结果，所以只再给两次机会：5 秒后、再 20 秒后。
# 第三次还念不出来多半是火山那边真出事了，再刷也是白花钱，放弃并告诉用户。
SPEECH_RETRY_DELAYS: tuple[float, ...] = (5.0, 20.0)

# 一通电话里最多补念几条「已经不再响铃」的汇报。和 __main__.MAX_SPOKEN_BACKLOG 一个道理：
# 念多了记不住。剩下的在 App 里仍是未读，下一通接着补。
MAX_BACKLOG_PER_CALL = 2

# 通话里念完一条「要你批准」，后面还有别的在等：最多留这么久给他按键 / 开口，再念下一条。
DECISION_PAUSE = 8.0

__all__ = [
    "AnnouncementDispatcher",
    "MAX_ANNOUNCE_ATTEMPTS",
    "POLL_INTERVAL_SECONDS",
    "RETRY_COOLDOWN_SECONDS",
]


class AnnouncementDispatcher:
    def __init__(
        self,
        tasks: TaskClient,
        notifiers: list[Notifier],
        *,
        owner: str = "",
        poll_interval: float = POLL_INTERVAL_SECONDS,
        cooldown: float = RETRY_COOLDOWN_SECONDS,
        claim_ttl: float = CLAIM_TTL_SECONDS,
        preempt: Callable[[PendingAnnouncement], bool] | None = None,
        speech_retry_delays: tuple[float, ...] = SPEECH_RETRY_DELAYS,
        on_speech_give_up: Callable[[PendingAnnouncement], Awaitable[None]] | None = None,
        deferred: Callable[[PendingAnnouncement], bool] | None = None,
        busy: Callable[[], bool] | None = None,
        on_drained: Callable[[], Awaitable[None]] | None = None,
        decision_pause: float = DECISION_PAUSE,
    ) -> None:
        self._tasks = tasks
        self._notifiers = list(notifiers)
        self._owner = owner
        self._poll_interval = poll_interval
        self._cooldown = cooldown
        self._claim_ttl = claim_ttl
        self._preempt = preempt
        # 键是 (task_id, status, 稿子)：见模块文档「冷却按任务 × 状态记」。
        self._last_attempt: dict[tuple[str, str, str], float] = {}
        # 在通话里念过、却没销成账的：通话里不看上面那个冷却，靠它挡着别一遍遍重念。
        self._last_read: dict[tuple[str, str, str], float] = {}
        # 按过「稍后」的（task-server 也记一份；这份兜住它是老版本、或者那一下没记上）。
        self._declined: set[tuple[str, str, str]] = set()
        # 这通电话里补念了几条已经不再响铃的汇报。
        self._backlog_read = 0
        # 有连接正在自己取汇报念（点通知进来的）：等它念完再说。
        self._busy = busy
        # 没有要念的了：在等下一条的那通电话可以收线了。
        self._on_drained = on_drained
        # 这一轮之后要马上再看一轮（让位、念失败了接着念下一条）。
        self._again = False
        # 通话里刚念完的那条「要你批准」，和最多等它到什么时候。
        self._decision_pause = decision_pause
        self._deciding: tuple[PendingAnnouncement, float] | None = None
        # 通话里还在等着念的：电话一挂，它们留着之后一起响，不马上又响。
        self._waiting_in_call: set[tuple[str, str, str]] = set()
        # 「队列里多了一条，别等下一轮了」（2026-09-29，见 poke）。
        self._wake = asyncio.Event()
        # 合成失败重念（第七轮）：键是 (task_id, status, 稿子)——同一个任务又挂上
        # 一条稿子不同的请求就是新的一条，从头算。值：失败了几次 / 最早何时再念。
        self._speech_retry_delays = tuple(speech_retry_delays)
        self._on_speech_give_up = on_speech_give_up
        self._speech_failures: dict[tuple[str, str, str], int] = {}
        self._retry_at: dict[tuple[str, str, str], float] = {}
        self._retry_timers: list[asyncio.TimerHandle] = []
        # 念到一半挂断的汇报：键 → 截止时刻。截止前只在「有连接正在持续通话」时念
        # （不看冷却），过了截止就回到普通规则。
        self._held_for_call: dict[tuple[str, str, str], float] = {}
        # 有人正在看这条汇报所属的会话：先不响（见模块文档）。记下来只为日志只打一次。
        self._deferred = deferred
        self._deferred_logged: set[tuple[str, str]] = set()

    def poke(self) -> None:
        """有播报该念了（task 事件刚到）：不等轮询周期，马上再看一轮队列。

        正在念上一条时戳一下也不丢——念完回到循环就立刻开下一轮。这正是
        「念完要你批准 → 紧接着念做完了」中间不留几秒空当的办法。
        """
        self._wake.set()

    async def run_forever(self) -> None:
        log.info(
            "播报分发已启动",
            通道=[n.name for n in self._notifiers],
            owner=self._owner or "（不认领）",
        )
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("播报调度异常，稍后重试")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self._poll_interval)
            self._wake.clear()

    def new_call(self) -> None:
        """有人刚进入持续通话：补念的条数重新数，马上看一轮队列。"""
        self._backlog_read = 0
        self.poke()

    async def run_once(self) -> int:
        """处理一轮待播报队列，返回本轮送出的通知数（0 或 1）。见 :meth:`_round`。"""
        if self._busy is not None and self._busy():
            return 0
        self._again = False
        sent = await self._round()
        if self._again:
            self._wake.set()
        elif not sent and self._deciding is None and self._on_drained is not None:
            await self._on_drained()
        return sent

    async def _round(self) -> int:
        """处理一轮待播报队列。

        **一轮至多一条**。队列里积压 30 个的时候，逐条通知会变成连环呼叫
        （实测把手机打炸了）；而且用户正在听一条播报时也不该被另一条插进来。
        排在后面的那些留给下一轮，冷却表保证轮换。
        """
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败", error=str(exc))
            return 0

        self._forget_gone_retries(pending)
        if not pending:
            self._deciding = None
            self._waiting_in_call.clear()
            return 0
        in_call = self._someone_in_call(pending[0])
        if in_call:
            self._waiting_in_call = {self._retry_key(i) for i in pending}
            if await self._still_deciding():
                return 0
        else:
            self._backlog_read = 0
            self._deciding = None
            until = time.monotonic() + self._cooldown
            for key in self._waiting_in_call & {self._retry_key(i) for i in pending}:
                if key not in self._retry_at:
                    self._held_for_call.setdefault(key, until)
            self._waiting_in_call.clear()
        # 要你批准的请求排在汇报前面（2026-10-06 B3，优先级表见决策记录）：两条同时在等时
        # 先念请求；同一档保持 task-server 给的先后。
        pending = sorted(
            pending, key=lambda item: 0 if report_category(item.status) == APPROVAL else 1
        )
        if in_call:
            # 通话里：还会响铃的先念，不再响铃的补在最后，新的先念。
            given_up = [i for i in pending if self._given_up(i)]
            pending = [i for i in pending if not self._given_up(i)]
            pending += sorted(
                reversed(given_up), key=lambda i: 0 if report_category(i.status) == APPROVAL else 1
            )

        # 通道可用性每轮问一次，和具体哪条播报无关（SIP 要问一次 ARI，
        # 逐条问就是每轮 N 次 HTTP）。一条都不可用就整轮不做事。
        live = [n for n in self._notifiers if await n.ready()]
        if not live:
            return 0

        for item in pending:
            if not item.announcement:
                log.debug("任务没有播报稿，跳过", task=item.task_id)
                continue
            if report_category(item.status) is None:
                # 不在「要你批准 / 出错了 / 做完了」三类里（比如用户自己取消的
                # 任务的回执）：只进 transcript，不响铃不念，直接销账。
                await self._settle_silently(item)
                continue
            # 每条通道自己判断"这条还归不归我管"（一般是试满次数没有）。
            # 全都不要就跳过这条看下一条 —— 不是整轮罢工，否则队首一条
            # 试满次数的播报会把后面所有人挡住。
            channels = [n for n in live if n.wants(item)]
            backlog = in_call and self._given_up(item)
            if backlog:
                if (
                    report_category(item.status) != APPROVAL
                    and self._backlog_read >= MAX_BACKLOG_PER_CALL
                ):
                    continue
                channels = [n for n in live if getattr(n, "reads_in_call", False)]
            elif self._is_declined(item):
                continue
            if not channels:
                continue
            key = (item.task_id, item.status)
            if self._being_viewed(item):
                if key not in self._deferred_logged:
                    self._deferred_logged.add(key)
                    log.info(
                        "有人正在看这个会话，汇报先不响，等 App 显示后记成已读",
                        task=item.task_id,
                        agent_session=item.agent_session_id,
                    )
                continue
            self._deferred_logged.discard(key)
            retry_key = self._retry_key(item)
            retry_at = self._retry_at.get(retry_key)
            held_until = self._held_for_call.get(retry_key)
            if held_until is not None and time.monotonic() >= held_until:
                self._held_for_call.pop(retry_key, None)
                held_until = None
            if held_until is not None:
                # 挂断时没念完：只在有人正在通话里时接着念，不看冷却。
                if not self._someone_in_call(item):
                    continue
            elif retry_at is not None:
                # 合成失败等重念：按退避时刻表，不看 120 秒冷却。
                if time.monotonic() < retry_at:
                    continue
            else:
                # 通话里只认「刚念过」：响铃没接到的那几条，接起来就该念。
                last = (self._last_read if in_call else self._last_attempt).get(retry_key)
                if last is not None and time.monotonic() - last < self._cooldown:
                    continue
            if not await self._claim(item):
                continue

            started = self._last_attempt[retry_key] = time.monotonic()
            self._last_read[retry_key] = started
            self._retry_at.pop(retry_key, None)
            self._held_for_call.pop(retry_key, None)
            for channel in channels:
                try:
                    delivered = await channel.notify(item)
                except ReportCutByHangup:
                    self._hold_for_next_call(item)
                    await self.hold_pending()
                    return 0
                except ReportYielded:
                    # 给刚到的请求让了位（2026-10-06 B3）：不进冷却，马上再看一轮——
                    # 请求排在前面先念，这条随后从头再念。
                    log.info("汇报给请求让位，马上再看一轮", task=item.task_id)
                    self._last_attempt.pop(retry_key, None)
                    self._last_read.pop(retry_key, None)
                    self._again = True
                    return 0
                except ReportSpeechFailed:
                    # 念了，没念出来：不销账、不转下一条通道，按退避重念。
                    # 后面还有别的就接着念，别为这一条把电话收了。
                    await self._speech_failed(item)
                    self._again = in_call or self._someone_in_call(item)
                    return 0
                except Exception:
                    # 一条通道炸了不该连累后面那条 —— 那正是分层兜底的意义。
                    log.exception("通知通道异常", 通道=channel.name, task=item.task_id)
                    continue
                if delivered:
                    self._speech_failures.pop(retry_key, None)
                    if getattr(channel, "last_outcome", None) == "withdrawn":
                        self._last_read.pop(retry_key, None)
                    if backlog and report_category(item.status) != APPROVAL:
                        self._backlog_read += 1
                    if report_category(item.status) == APPROVAL and self._decision_pause > 0:
                        self._deciding = (item, time.monotonic() + self._decision_pause)
                    # 还在通话里：马上看有没有下一条。
                    self._again = self._someone_in_call(item)
                    return 1
                outcome = getattr(channel, "last_outcome", None)
                if outcome in ("timeout", "declined"):
                    self._last_read.pop(retry_key, None)
                    await self._share_round(item, channel, started, declined=outcome == "declined")
                    if self._is_declined(item):
                        return 0  # 他说了「稍后」：别再换个通道找他
            return 0
        return 0

    async def _still_deciding(self) -> bool:
        """刚念完的那条「要你批准」还在等他拿主意（拿了、或者等够了就不等）。"""
        if self._deciding is None:
            return False
        item, until = self._deciding
        if time.monotonic() < until:
            try:
                now = await self._tasks.get_task(item.task_id)
            except TaskServerError:
                return True
            if now.status == item.status:
                return True
        self._deciding = None
        return False

    def _is_declined(self, item: PendingAnnouncement) -> bool:
        """响铃时按过「稍后」的汇报。「要你批准」不算：agent 在等，照旧再响。"""
        return report_category(item.status) in (DONE, ERROR) and (
            item.declined or self._retry_key(item) in self._declined
        )

    def _given_up(self, item: PendingAnnouncement) -> bool:
        """不会再为它响铃了：按过「稍后」，或者没有通道还要它。

        能在通话里念的通道说了算（Bark 要不要推是另一回事）；一条都没有（SIP）就看全部。"""
        ringers = [n for n in self._notifiers if getattr(n, "reads_in_call", False)]
        return self._is_declined(item) or not any(n.wants(item) for n in ringers or self._notifiers)

    async def _share_round(
        self, lead: PendingAnnouncement, channel: Notifier, started: float, *, declined: bool
    ) -> None:
        """一轮铃没人接 / 被拒：在等的每一条都算响过了，一起进冷却（见模块文档）。"""
        if declined:
            await self._decline(lead)
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败，这一轮只记在领头那条上", error=str(exc))
            return
        joined = 0
        for item in pending:
            category = report_category(item.status)
            key = self._retry_key(item)
            if item.task_id == lead.task_id or not item.announcement or category is None:
                continue
            if self._is_declined(item) or not channel.wants(item) or self._being_viewed(item):
                continue
            if key in self._held_for_call or key in self._retry_at:
                continue
            last = self._last_attempt.get(key)
            if last is not None and time.monotonic() - last < self._cooldown:
                # 上一轮的还在冷却：和这一轮对齐，下次一起响。请求不为汇报往后推。
                if category != APPROVAL or report_category(lead.status) == APPROVAL:
                    self._last_attempt[key] = started
            else:
                self._last_attempt[key] = started
                joined += 1
                try:
                    await self._tasks.record_announce_attempt(item.task_id)
                except TaskServerError as exc:
                    log.warning("记录播报尝试失败", task=item.task_id, error=str(exc))
            if declined:
                await self._decline(item)
        if joined:
            log.info("这一轮铃也算上了同时在等的", 领头=lead.task_id, 另有=joined, 被拒=declined)

    async def _decline(self, item: PendingAnnouncement) -> None:
        if report_category(item.status) not in (DONE, ERROR):
            return
        self._declined.add(self._retry_key(item))
        log.info("用户按了「稍后」，这条汇报不再响铃，仍算未读", task=item.task_id, kind=item.status)
        try:
            await self._tasks.record_announce_declined(item.task_id, status=item.status)
        except TaskServerError as exc:
            log.warning("「稍后」没记进 task-server，网关重启后可能再响", task=item.task_id, error=str(exc))

    async def declined_late(self, task_id: str) -> None:
        """「稍后」来晚了：网络慢，网关这边那一轮已经按没人接结束了。照样算数。"""
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败，迟到的「稍后」没记上", task=task_id, error=str(exc))
            return
        for item in pending:
            if item.task_id == task_id:
                await self._decline(item)

    async def hold_pending(self) -> None:
        """电话被挂断了：还没念到的也留着，别一条条接着响。"""
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError:
            return
        until = time.monotonic() + self._cooldown
        for item in pending:
            if item.announcement and report_category(item.status) and not self._given_up(item):
                self._held_for_call.setdefault(self._retry_key(item), until)

    def _being_viewed(self, item: PendingAnnouncement) -> bool:
        """这条汇报所属的会话正开在某台设备的前台会话页上，且没人在持续通话里。"""
        if self._deferred is None or report_category(item.status) not in (DONE, ERROR):
            return False
        if self._someone_in_call(item):
            return False
        try:
            return bool(self._deferred(item))
        except Exception:
            log.exception("判断有没有人在看会话时出错，照常响铃", task=item.task_id)
            return False

    def _someone_in_call(self, item: PendingAnnouncement) -> bool:
        if self._preempt is None:
            return False
        try:
            return bool(self._preempt(item))
        except Exception:
            log.exception("持续通话判断失败，按不在通话处理", task=item.task_id)
            return False

    def _hold_for_next_call(self, item: PendingAnnouncement) -> None:
        """念到一半挂断：不销账、不马上重念，留到下一通电话（见模块文档）。"""
        key = self._retry_key(item)
        self._last_read.pop(key, None)
        self._held_for_call[key] = time.monotonic() + self._cooldown
        log.info(
            "汇报念到一半挂断了，不销账；再打进来就接着念，否则冷却过了照常送",
            task=item.task_id,
            kind=item.status,
            最多留秒=self._cooldown,
        )

    @staticmethod
    def _retry_key(item: PendingAnnouncement) -> tuple[str, str, str]:
        return (item.task_id, item.status, (item.announcement or "").strip())

    def _forget_gone_retries(self, pending: list[PendingAnnouncement]) -> None:
        """队列里已经没有的（销了账、状态变了、稿子换了）：重念计数一起扔掉。

        这正是「失败后重试时那条批准请求已经被决定了」的处理：它在队列里已经
        是另一个状态（或者根本不在了），旧的那一条永远不会再被挑出来念。
        """
        live = {self._retry_key(item) for item in pending}
        for key in [k for k in self._held_for_call if k not in live]:
            self._held_for_call.pop(key, None)
        for key in [k for k in self._speech_failures if k not in live]:
            self._speech_failures.pop(key, None)
            self._retry_at.pop(key, None)
            log.info("等重念的汇报已经过时（状态变了或销账了），不再念", task=key[0], 状态=key[1])

    async def _speech_failed(self, item: PendingAnnouncement) -> None:
        key = self._retry_key(item)
        failures = self._speech_failures.get(key, 0) + 1
        if failures <= len(self._speech_retry_delays):
            self._speech_failures[key] = failures
            delay = self._speech_retry_delays[failures - 1]
            self._retry_at[key] = time.monotonic() + delay
            log.warning(
                "汇报没念出来（合成失败），不销账，稍后重念",
                task=item.task_id,
                kind=item.status,
                第几次失败=failures,
                秒后重念=delay,
            )
            # 到点叫醒自己：不干等下一个 3 秒轮询，也不靠别的事件。
            loop = asyncio.get_running_loop()
            self._retry_timers = [h for h in self._retry_timers if not h.cancelled()]
            self._retry_timers.append(loop.call_later(delay + 0.05, self.poke))
            return
        self._speech_failures.pop(key, None)
        self._retry_at.pop(key, None)
        log.warning(
            "汇报重念几次都没念出来，放弃（文字在 App 里）",
            task=item.task_id,
            kind=item.status,
            失败次数=failures,
        )
        # 销账：放弃就是不再念。文字在 transcript 里本来就有；不销的话下一轮
        # 冷却一过又会被挑出来，等于没有上限。
        try:
            await self._tasks.mark_announced(item.task_id, status=item.status)
        except TaskServerError as exc:
            log.warning("放弃重念时销账失败", task=item.task_id, error=str(exc))
        if self._on_speech_give_up is not None:
            try:
                await self._on_speech_give_up(item)
            except Exception:
                log.exception("放弃重念的横幅没发出去", task=item.task_id)

    async def _settle_silently(self, item: PendingAnnouncement) -> None:
        try:
            await self._tasks.mark_announced(item.task_id)
        except TaskServerError as exc:
            log.warning("静默销账失败", task=item.task_id, error=str(exc))
            return
        log.info("这条播报不念，只进 transcript", task=item.task_id, kind=item.status)

    async def _claim(self, item: PendingAnnouncement) -> bool:
        """向 task-server 认领这一条，避免两个网关进程同时通知。

        没配 ``owner`` 就不认领（单进程部署）。认领接口本身出问题时**放行**：
        重复播报是烦人，认领挂了就整条链路不播报是致命的，两害相权。
        """
        if not self._owner:
            return True
        preempt = False
        if self._preempt is not None:
            try:
                preempt = bool(self._preempt(item))
            except Exception:
                log.exception("抢占判断失败，按普通认领处理", task=item.task_id)
        try:
            if preempt:
                granted = await self._tasks.claim_announcement(
                    item.task_id, owner=self._owner, ttl=self._claim_ttl, preempt=True
                )
            else:
                granted = await self._tasks.claim_announcement(
                    item.task_id, owner=self._owner, ttl=self._claim_ttl
                )
        except TaskServerError as exc:
            log.warning("认领播报失败，仍按可播报处理", task=item.task_id, error=str(exc))
            return True
        if not granted:
            log.debug("这条播报被另一个网关进程认领了", task=item.task_id)
        return granted

    async def undelivered(self) -> list[PendingAnnouncement]:
        """已经没有任何通道愿意再试、还没送达的结果。用户主动打进来时告诉他。

        判据从"试满 3 次"改成"没有一条通道还要它"，两者在只有 SIP 的进程里
        完全等价（``SipNotifier.wants`` 就是那个次数判断），但把"放弃"的定义
        留在了通道自己手里 —— 将来加一条通道，这里不用跟着改。
        """
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取未送达结果失败", error=str(exc))
            return []
        return [
            item
            for item in pending
            if item.announcement and self._given_up(item)
        ]
