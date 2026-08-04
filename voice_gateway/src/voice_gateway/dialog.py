"""电话对话的意图路由。

**刻意不用 LLM 分类。** 需要识别的特殊意图只有四个 —— 查进度、确认、否决、
挂断 —— 其余一律当作派活，因为派活的内容就是用户说的原话，不需要理解，
原样转交给 Claude Code 即可。规则匹配零延迟、可测试；多一次 LLM 调用只会在
本就偏慢的链路上再加一秒，换不来什么。

一个关键约束：**「好的」「行」这类词只在有待确认任务时才算放行**。否则用户
随口一句"好的"就会误触发某个危险操作 —— 这是安全边界的一部分，不只是体验问题。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum, auto

import structlog

from .taskclient import TaskClient, TaskServerError

log = structlog.get_logger(__name__)


class Intent(Enum):
    DISPATCH = auto()   # 派活：默认归宿
    STATUS = auto()     # 问进度
    APPROVE = auto()    # 放行待确认的危险操作
    DENY = auto()       # 否决
    HANGUP = auto()     # 结束通话


# 挂断意图。放在最前面判断 —— 用户想结束时不该再被派活逻辑截住。
_HANGUP = re.compile(
    r"(再见|拜拜|挂了|挂断|结束通话|没事了|没别的了|就这样|先这样)"
)

_STATUS = re.compile(
    r"(进度|在忙什么|在干什么|干到哪|到哪了|怎么样了|好了没|完成了(吗|没)|"
    r"几个(任务|活)|什么情况|现在在)"
)

# 确认/否决只在有待确认任务时才参与匹配，见 classify()。
#
# 这两条的正确性是安全边界的一部分：把「不可以」读成同意，等于替用户批准了
# 一次危险操作。所以做了两重防护 ——
#   1. 否决模式显式覆盖「不+肯定词」的各种说法；
#   2. 肯定模式加否定字的逆序断言，即便漏了某种说法，只要前面有否定字就不认。
_NEGATIONS = "不别甭勿没"
_APPROVE = re.compile(
    rf"(?<![{_NEGATIONS}])(可以|好的|好吧|行吧|^行$|继续|确认|同意|批准|没问题|去吧|执行)"
)
_DENY = re.compile(
    r"(不要|不行|不可以|不用|不继续|不确认|不同意|不批准|不执行|"
    r"别|取消|算了|停|放弃|否决|拒绝)"
)


@dataclass(frozen=True, slots=True)
class Decision:
    intent: Intent
    # 派活时是原话，其余为空
    instruction: str = ""


def classify(text: str, *, awaiting_confirmation: bool = False) -> Decision:
    """判断用户这句话想干什么。"""
    cleaned = text.strip()
    if not cleaned:
        return Decision(Intent.DISPATCH, "")

    if _HANGUP.search(cleaned):
        return Decision(Intent.HANGUP)

    # 否决优先于确认：「不用了」里含「用」，「不行」里含「行」，
    # 先判否决才不会把拒绝读成同意。
    if awaiting_confirmation:
        if _DENY.search(cleaned):
            return Decision(Intent.DENY)
        if _APPROVE.search(cleaned):
            return Decision(Intent.APPROVE)

    if _STATUS.search(cleaned):
        return Decision(Intent.STATUS)

    return Decision(Intent.DISPATCH, cleaned)


class DialogRouter:
    """把识别出的文本变成对 task-server 的动作，并给出要念的回复。

    作为 :class:`~voice_gateway.session.CallSession` 的 responder 使用。
    """

    def __init__(self, client: TaskClient, caller_id: str) -> None:
        self._client = client
        self._caller_id = caller_id
        # 当前正在等用户口头确认的任务
        self.pending_task_id: str | None = None
        self.should_hang_up = False

    async def __call__(self, text: str) -> str | None:
        decision = classify(text, awaiting_confirmation=self.pending_task_id is not None)
        log.info("意图", intent=decision.intent.name, text=text[:60])
        try:
            return await self._act(decision)
        except TaskServerError as exc:
            log.warning("task-server 调用失败", error=str(exc))
            return "抱歉，后台服务连不上，稍后再试。"

    async def _act(self, decision: Decision) -> str | None:
        if decision.intent is Intent.HANGUP:
            self.should_hang_up = True
            return "好的，有需要再打给我。"

        if decision.intent is Intent.STATUS:
            return (await self._client.status()).spoken

        if decision.intent is Intent.APPROVE:
            task_id, self.pending_task_id = self.pending_task_id, None
            assert task_id is not None
            return (await self._client.approve(task_id)).spoken

        if decision.intent is Intent.DENY:
            task_id, self.pending_task_id = self.pending_task_id, None
            assert task_id is not None
            return (await self._client.deny(task_id)).spoken

        if not decision.instruction:
            return None
        reply = await self._client.dispatch(decision.instruction, self._caller_id)
        return reply.spoken

    def expect_confirmation(self, task_id: str) -> None:
        """告知路由器现在有个任务在等口头放行。

        回拨播报「要我继续吗？」之后调用，这样接下来的「可以」才会被当成放行。
        """
        self.pending_task_id = task_id
