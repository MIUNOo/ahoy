# SPDX-License-Identifier: AGPL-3.0-only
"""播放锁，带优先级（2026-10-06 B3：播报积压时决定类的要能打断重听）。

用户原话：「如果有多个播报存在会积压，比如在活干完的前一段时间点击了重听他会重新播报上
一次，之后在这个过程中要是又有要批准的任务并且又点击了自动会有点乱……自动批准，或者
决策的优先级肯定要比重播高，所以它们应该是可以打断重播的」。

以前一通电话里所有要念的话抢的是同一把 ``asyncio.Lock``：先到先念，谁也打断不了谁。
重听念着的时候来了一条「要你批准」，它得等重听念完；按 5 的确认又得等「要你批准」
念完——用户听到的就是几条话乱着来。

现在换成这把「话筒」（:class:`SpeechFloor`）：

- 排队的按优先级来，同一档先来先念；
- 新来的一句比正在念的那句优先级高、并且规则允许它打断（:data:`PREEMPTS`）：正在念
  的那句的 ``turn.preempted`` 被置位，念的那一边（``CallSession._say_locked``）看到就停、
  发 ``say_abort``；被打断的那一方自己决定是丢掉（重听 / 进度）还是排回去从头念（汇报 /
  请求），见 ``CallSession``。

优先级表（决策记录 2026-10-06 B3 有完整的一张）：

======== ======================================== =========================
档        是什么                                    正在念时被谁打断
======== ======================================== =========================
CONFIRM  决策确认（「好，批准了…」「好，自动批准       谁都不打断它
         已打开…」「好，不做了…」）
REPLY    问候、对说出口的话的回执、按键的其他回话     谁都不打断它（它也不打断谁）
REQUEST  要你批准 / 选择 / 批计划（needs_*）          CONFIRM → 排回去从头念
REPORT   任务汇报（做完 / 出错）                     CONFIRM、REQUEST → 排回去从头念
RECALL   按 3 进度、按 0 重听                         CONFIRM、REQUEST、REPORT → 丢掉
======== ======================================== =========================
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from enum import IntEnum


class SpeechPriority(IntEnum):
    """一句话的档位。数大的先念。"""

    RECALL = 1
    REPORT = 2
    REQUEST = 3
    REPLY = 4
    CONFIRM = 5


# 正在念的是 key 这一档时，哪些档新来能打断它。
PREEMPTS: dict[SpeechPriority, frozenset[SpeechPriority]] = {
    SpeechPriority.RECALL: frozenset(
        {SpeechPriority.REPORT, SpeechPriority.REQUEST, SpeechPriority.CONFIRM}
    ),
    SpeechPriority.REPORT: frozenset({SpeechPriority.REQUEST, SpeechPriority.CONFIRM}),
    SpeechPriority.REQUEST: frozenset({SpeechPriority.CONFIRM}),
    SpeechPriority.REPLY: frozenset(),
    SpeechPriority.CONFIRM: frozenset(),
}


def preempts(incoming: SpeechPriority, current: SpeechPriority) -> bool:
    return incoming in PREEMPTS[current]


@dataclass(eq=False)
class Turn:
    """一次「拿到话筒」。"""

    priority: SpeechPriority
    label: str
    seq: int
    # 有更要紧的话要念：念的那一边看到就停。
    preempted: asyncio.Event = field(default_factory=asyncio.Event)
    # 被哪一档打断的（日志用）。
    preempted_by: SpeechPriority | None = None
    # 让给一条**还没排进来**的请求（分发器正卡在这条汇报上，请求要等它让出来才会
    # 来；见 ``CallSession.yield_for_request``）。这种让位不能在这里原地排回去——
    # 那样分发器永远等不到它念完——而是整条交还给分发器，排到请求后面。
    yielded: bool = False
    granted: asyncio.Future | None = None


class SpeechFloor:
    """带优先级的播放锁。只在一个事件循环里用，不跨线程。"""

    def __init__(self, on_preempt: Callable[[Turn, SpeechPriority], None] | None = None) -> None:
        self._holder: Turn | None = None
        self._waiting: list[Turn] = []
        self._seq = itertools.count()
        self._on_preempt = on_preempt

    def locked(self) -> bool:
        """有人拿着话筒（和 ``asyncio.Lock.locked`` 同义，门控看它）。"""
        return self._holder is not None

    @property
    def holder(self) -> Turn | None:
        return self._holder

    @property
    def waiting(self) -> list[Turn]:
        """排着的（按轮到的先后）。"""
        return sorted(self._waiting, key=_order)

    async def acquire(self, priority: SpeechPriority, label: str = "") -> Turn:
        turn = Turn(priority=priority, label=label, seq=next(self._seq))
        if self._holder is None and not self._waiting:
            self._holder = turn
            return turn
        turn.granted = asyncio.get_running_loop().create_future()
        self._waiting.append(turn)
        holder = self._holder
        if holder is not None and preempts(priority, holder.priority):
            self.preempt(holder, priority)
        try:
            await turn.granted
        except BaseException:
            if turn in self._waiting:
                self._waiting.remove(turn)
            elif self._holder is turn:
                # 刚轮到它、还没醒过来就被取消了：话筒交给下一个。
                self.release(turn)
            raise
        return turn

    def release(self, turn: Turn) -> None:
        if self._holder is not turn:
            return
        self._holder = None
        while self._waiting:
            nxt = min(self._waiting, key=_order)
            self._waiting.remove(nxt)
            if nxt.granted is None or nxt.granted.done():
                continue
            self._holder = nxt
            nxt.granted.set_result(None)
            return

    def preempt(self, turn: Turn, by: SpeechPriority) -> bool:
        """让 ``turn`` 停下来让位。已经在让了就是空操作。"""
        if turn.preempted.is_set():
            return False
        turn.preempted_by = by
        turn.preempted.set()
        if self._on_preempt is not None:
            self._on_preempt(turn, by)
        return True

    @contextlib.asynccontextmanager
    async def turn(self, priority: SpeechPriority, label: str = "") -> AsyncIterator[Turn]:
        held = await self.acquire(priority, label)
        try:
            yield held
        finally:
            self.release(held)


def _order(turn: Turn) -> tuple[int, int]:
    return (-int(turn.priority), turn.seq)
