"""回电播报：任务有结果了，主动打给用户。

轮询 task-server 的待播报队列，对每个任务经 ARI 拨一路到用户分机，
``appArgs`` 带上 ``announce`` 和任务号。接通后走的是和呼入完全相同的媒体
路径，只是开场白换成播报稿 —— 所以听完还能接着追问，不是单向通知。

**为什么用轮询而不是让 task-server 回调网关**：方向反过来会让 task-server
需要知道网关的地址、需要处理网关不在线时的重试和积压。轮询则把状态都留在
task-server 的 SQLite 里，网关随时重启都不会丢播报，代价只是最多晚一个周期。
"""

from __future__ import annotations

import asyncio
import time

import structlog

from .ari import AriClient, AriError
from .taskclient import PendingAnnouncement, TaskClient, TaskServerError

log = structlog.get_logger(__name__)

POLL_INTERVAL_SECONDS = 3.0

# 同一个任务两次拨号之间的最短间隔。用户没接、占线、软电话退到后台都会让
# 呼出失败，而任务在被成功播报前会一直留在待播报队列里 —— 没有冷却就会变成
# 每 3 秒骚扰一次。
RETRY_COOLDOWN_SECONDS = 120.0

# 同一个任务最多拨几次。iOS 上软电话退到后台就打不进去，没有上限的话
# 任务会永远留在队列里每两分钟骚扰一次。超过上限就不再打，改在用户
# 主动打进来时告诉他 —— 见 undelivered()。
MAX_ANNOUNCE_ATTEMPTS = 3


class AnnouncementDispatcher:
    def __init__(
        self,
        tasks: TaskClient,
        ari: AriClient,
        *,
        extension: str,
        poll_interval: float = POLL_INTERVAL_SECONDS,
        cooldown: float = RETRY_COOLDOWN_SECONDS,
        max_attempts: int = MAX_ANNOUNCE_ATTEMPTS,
    ) -> None:
        self._max_attempts = max_attempts
        self._tasks = tasks
        self._ari = ari
        self._extension = extension
        self._poll_interval = poll_interval
        self._cooldown = cooldown
        self._last_attempt: dict[str, float] = {}

    async def run_forever(self) -> None:
        log.info("回电播报调度已启动", extension=self._extension)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("播报调度异常，稍后重试")
            await asyncio.sleep(self._poll_interval)

    async def run_once(self) -> int:
        """处理一轮待播报队列，返回本轮发起的呼叫数。"""
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取待播报队列失败", error=str(exc))
            return 0

        if not pending:
            return 0

        # 线路上有任何通话就不拨。
        #
        # 这条比「每轮只拨一路」重要得多 —— 后者每轮挑的是**不同**的任务，
        # 队列里积压 30 个就会变成每几秒拨一个新号码的连环呼叫。实测把手机
        # 打炸了。而且用户正在通话中时也不该被另一路播报插进来。
        if not await self._line_is_idle():
            return 0

        for item in pending:
            if not self._should_call(item):
                continue
            return 1 if await self._place_call(item) else 0
        return 0

    async def _line_is_idle(self) -> bool:
        try:
            channels = await self._ari.active_channels()
        except AriError as exc:
            # 拿不到通道状态时宁可不拨 —— 打扰的代价远大于晚播报一轮
            log.warning("无法确认线路状态，本轮不回拨", error=str(exc))
            return False
        if channels:
            log.debug("线路忙，本轮不回拨", channels=len(channels))
            return False
        return True

    def _should_call(self, item: PendingAnnouncement) -> bool:
        if not item.announcement:
            log.debug("任务没有播报稿，跳过", task=item.task_id)
            return False
        if item.attempts >= self._max_attempts:
            return False
        last = self._last_attempt.get(item.task_id)
        if last is not None and time.monotonic() - last < self._cooldown:
            return False
        return True

    async def undelivered(self) -> list[PendingAnnouncement]:
        """已经放弃回拨、还没送达的结果。用户主动打进来时告诉他。"""
        try:
            pending = await self._tasks.pending_announcements()
        except TaskServerError as exc:
            log.warning("拉取未送达结果失败", error=str(exc))
            return []
        return [
            item
            for item in pending
            if item.announcement and item.attempts >= self._max_attempts
        ]

    async def _place_call(self, item: PendingAnnouncement) -> bool:
        self._last_attempt[item.task_id] = time.monotonic()
        # 先记账再拨号：反过来的话，拨号抛异常就会漏记，重试次数永远到不了
        # 上限，"放弃"也就永远不会发生。
        try:
            await self._tasks.record_announce_attempt(item.task_id)
        except TaskServerError as exc:
            log.warning("记录回拨尝试失败，本轮跳过", task=item.task_id, error=str(exc))
            return False
        try:
            channel = await self._ari.originate(
                f"PJSIP/{self._extension}",
                app_args=("announce", item.task_id),
                caller_id="agent",
            )
        except AriError as exc:
            log.warning("回拨失败", task=item.task_id, error=str(exc))
            return False
        log.info(
            "已发起回拨播报",
            task=item.task_id,
            status=item.status,
            channel=channel,
        )
        return True
