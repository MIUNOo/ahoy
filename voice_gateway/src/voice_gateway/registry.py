# SPDX-License-Identifier: AGPL-3.0-only
"""ARI 与 AudioSocket 之间的交接台。

一路通话的信息分散在两个通道里：主叫号码、通道 id 只有 ARI 事件里有，而音频
只从 AudioSocket 的 TCP 连接来，后者除了一个 UUID 什么都不带。

流程是：ARI 收到 ``StasisStart`` → 生成 UUID 并在这里登记 → 把通道推回拨号计划
→ Asterisk 执行 ``AudioSocket()`` → TCP 连上来 → 凭 UUID 取回上下文。

登记总是发生在 ``continue`` 之前，所以正常情况下取的时候一定已经在了；但网络
和调度都不保证顺序，``claim`` 仍然支持短暂等待，避免偶发竞态把电话打死。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Literal

import structlog

log = structlog.get_logger(__name__)

Direction = Literal["inbound", "outbound"]

# 登记后多久没人来认领就清掉，防止呼叫失败时条目堆积。
DEFAULT_TTL_SECONDS = 120.0


@dataclass(frozen=True, slots=True)
class CallContext:
    """一路通话的完整身份信息。"""

    call_uuid: str
    channel_id: str
    caller_number: str
    direction: Direction
    # 呼出播报时携带，指向要播报的那个任务
    task_id: str | None = None
    # 这通电话/这条 WS 连接当前绑在哪个 agent 会话上（task-server 的 Session）。
    #
    # 电话入口不带：那条路没有选会话的 UI，派活时留空由 task-server 落到
    # 「最近活跃」的会话，和 M3 之前的行为一致。App 发过 session_open 之后
    # 才有值。**注意命名**：这里的 "session" 一律指 agent 会话，网关自己的
    # CallSession 说的是一通电话，两者不是一回事。
    agent_session_id: str | None = None
    registered_at: float = field(default_factory=time.monotonic)

    @property
    def is_announcement(self) -> bool:
        return self.direction == "outbound" and self.task_id is not None


class CallRegistry:
    """按 UUID 暂存待接入的通话上下文。"""

    def __init__(self, ttl_seconds: float = DEFAULT_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._pending: dict[str, CallContext] = {}
        self._waiters: dict[str, asyncio.Event] = {}

    def register(self, context: CallContext) -> None:
        self._evict_expired()
        self._pending[context.call_uuid] = context
        if event := self._waiters.get(context.call_uuid):
            event.set()
        log.debug(
            "通话已登记",
            uuid=context.call_uuid,
            direction=context.direction,
            caller=context.caller_number,
        )

    async def claim(self, call_uuid: str, *, timeout: float = 5.0) -> CallContext | None:
        """取出并移除上下文。尚未登记时最多等 timeout 秒。"""
        if context := self._pending.pop(call_uuid, None):
            self._waiters.pop(call_uuid, None)
            return context

        event = self._waiters.setdefault(call_uuid, asyncio.Event())
        try:
            await asyncio.wait_for(event.wait(), timeout)
        except asyncio.TimeoutError:
            log.warning("AudioSocket 连接带来未知 UUID", uuid=call_uuid)
            return None
        finally:
            self._waiters.pop(call_uuid, None)
        return self._pending.pop(call_uuid, None)

    def discard(self, call_uuid: str) -> None:
        """放弃一次登记，例如呼出在接通前就失败了。"""
        self._pending.pop(call_uuid, None)
        self._waiters.pop(call_uuid, None)

    def _evict_expired(self) -> None:
        now = time.monotonic()
        stale = [
            uuid
            for uuid, ctx in self._pending.items()
            if now - ctx.registered_at > self._ttl
        ]
        for uuid in stale:
            self._pending.pop(uuid, None)
            self._waiters.pop(uuid, None)
        if stale:
            log.info("清理超时未接入的登记", count=len(stale))

    def __len__(self) -> int:
        return len(self._pending)
