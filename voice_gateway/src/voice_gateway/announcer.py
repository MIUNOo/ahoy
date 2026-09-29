"""播报分发：任务有结果了，挑一条通道把它送到用户那里。

轮询 task-server 的待播报队列，对每条播报按顺序试各条
:class:`~voice_gateway.notifier.Notifier`：**WS 直推 → Bark 兜底 → SIP 回拨**。
谁先接下（返回 True）就停，本轮结束。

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
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable

import structlog

from .notifier import MAX_ANNOUNCE_ATTEMPTS, Notifier
from .speech_policy import report_category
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
    ) -> None:
        self._tasks = tasks
        self._notifiers = list(notifiers)
        self._owner = owner
        self._poll_interval = poll_interval
        self._cooldown = cooldown
        self._claim_ttl = claim_ttl
        self._preempt = preempt
        # 键是 (task_id, status)：见模块文档「冷却按任务 × 状态记」。
        self._last_attempt: dict[tuple[str, str], float] = {}
        # 「队列里多了一条，别等下一轮了」（2026-09-29，见 poke）。
        self._wake = asyncio.Event()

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

    async def run_once(self) -> int:
        """处理一轮待播报队列，返回本轮送出的通知数（0 或 1）。

        **一轮至多一条**。队列里积压 30 个的时候，逐条通知会变成连环呼叫
        （实测把手机打炸了）；而且用户正在听一条播报时也不该被另一条插进来。
        排在后面的那些留给下一轮，冷却表保证轮换。
        """
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败", error=str(exc))
            return 0

        if not pending:
            return 0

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
            if not channels:
                continue
            key = (item.task_id, item.status)
            last = self._last_attempt.get(key)
            if last is not None and time.monotonic() - last < self._cooldown:
                continue
            if not await self._claim(item):
                continue

            self._last_attempt[key] = time.monotonic()
            for channel in channels:
                try:
                    delivered = await channel.notify(item)
                except Exception:
                    # 一条通道炸了不该连累后面那条 —— 那正是分层兜底的意义。
                    log.exception("通知通道异常", 通道=channel.name, task=item.task_id)
                    continue
                if delivered:
                    return 1
            return 0
        return 0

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
            if item.announcement and not any(n.wants(item) for n in self._notifiers)
        ]
