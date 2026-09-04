"""后台任务执行器。

从队列里领任务、用 Agent SDK 跑、把结果落成终态，并生成可朗读的播报稿。

M2 之前这一层背着一堆补丁：``escalation_for`` 从中文描述里猜该放开哪些工具、
``AUTO_ESCALATION`` 在 auto 模式下"一次给足"、``MAX_APPROVAL_ROUNDS`` /
``MAX_DECISION_ROUNDS`` 两套死循环预算防着"批准了还是执行不了"。**它们全是
为了绕过猜测链路而生的**，链路一换就整批退役了：现在批准就是让阻塞中的
``can_use_tool`` 回调返回 allow，同一个进程从阻塞点往下走，没有"下一轮该给
哪些工具"这个问题，也就没有"批了还是执行不了"这个死循环。

现在一个任务只跑**一次** :func:`~task_server.runner.run_task`，中途可以停下来
问用户任意多次：

- **需要授权** —— 灰区工具落到回调，任务转 ``needs_confirm``，回拨请求放行。
  用户按 1 → Future 解析成 allow → 原进程继续。
- **岔路口** —— ``AskUserQuestion`` 走同一个回调，转 ``needs_choice``。
- **计划** —— plan 模式下的 ``ExitPlanMode`` 走同一个回调，转 ``needs_plan``。

三条出路仍然是 done / failed / cancelled，播报逻辑不变。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

from .policy import (
    ExecutionPolicy,
    PolicyViolation,
    resolve_workdir,
)
from .runner import (
    KIND_CHOICE,
    KIND_CONFIRM,
    KIND_PLAN,
    ClaudeNotFound,
    Decision,
    RunResult,
    ToolRequest,
    run_task,
)
from .runtime_state import AutoMode, PlanMode
from .store import InvalidTransition, Task, TaskStatus, TaskStore, WAITING_STATUSES
from .summarize import build_announcement, to_speech

log = structlog.get_logger(__name__)

# 队列空时的轮询间隔。任务由电话触发，频率很低，不值得为它引入消息队列。
POLL_INTERVAL_SECONDS = 1.0

# 一条权限请求最多挂多久。挂着的时候进程活着、模型停在那次工具调用上，
# 什么都不消耗——所以可以等很久。30 分钟之后判定"人不在"，deny 并掐掉这一轮，
# 免得一个没人管的任务永远占着执行器。
PERMISSION_TIMEOUT_SECONDS = 30 * 60

# auto 模式撞上岔路口时给模型的话。
#
# **不由我们代选。** 我们手上没有任何语义依据去判断哪个选项更对，代选等于
# 静默替用户做一个可能不可逆的决定。改为把"现在没人可问"这个事实告诉模型，
# 让它自己拍板——它至少读过上下文——并要求它在结尾说明选了哪个，
# 用户在完工回拨里能听见。技术上这是一次 deny：拒绝 AskUserQuestion 这次调用，
# 附上理由，模型读到之后继续干活。
AUTO_CHOICE_MESSAGE = (
    "自动模式开着，用户不在电脑前，没有人能回答这个问题。"
    "你自己判断走哪一条，把任务做完，不要再问。"
    "最后用一句话说明你替用户选了哪一个、为什么——这句会被念给他听。"
)

DENY_CONFIRM_MESSAGE = "用户拒绝了这个操作。换一个不需要该权限的办法，或者如实说明做不到。"
DENY_PLAN_MESSAGE = "用户否决了这份计划，不要执行，本轮到此为止。"
DENY_TIMEOUT_MESSAGE = "用户未响应"

Announcer = Callable[[Task], Awaitable[None]]

# 能经 approve()/deny() 处理的等待态：confirm 是放行一个灰区工具，
# plan 是批准执行已经出好的计划——两者都是"批/否一整个决定"。
# 不包含 NEEDS_CHOICE：选项要靠 choose(index) 指明选的是哪一个。
_APPROVABLE_STATUSES = frozenset({TaskStatus.NEEDS_CONFIRM, TaskStatus.NEEDS_PLAN})

# 停顿 kind → 任务状态。用字典而不是 if/elif 链，漏映射一种就是 KeyError，
# 不会悄悄退化成某个默认值。
_KIND_STATUS: dict[str, TaskStatus] = {
    KIND_CONFIRM: TaskStatus.NEEDS_CONFIRM,
    KIND_CHOICE: TaskStatus.NEEDS_CHOICE,
    KIND_PLAN: TaskStatus.NEEDS_PLAN,
}


@dataclass(slots=True)
class _Pending:
    """一条正挂着等人的权限请求。

    ``future`` 就是「按钮」的另一端：HTTP 那边 approve/deny/choose 往它里塞一个
    :class:`~task_server.runner.Decision`，阻塞在 ``can_use_tool`` 里的那次工具
    调用立刻醒过来继续跑。**活在进程内存里**，所以进程一死这次调用就丢了——
    会话本身可以 resume，不丢历史，只丢这一次调用（见方案文档「权限」一节）。
    """

    request: ToolRequest
    future: asyncio.Future


class TaskExecutor:
    """串行执行任务队列。

    仍然是全局串行：一个任务卡在等授权时，别的任务排队等着。按会话并发是 M3
    的事（那时才有"会话"这个单位）。
    """

    def __init__(
        self,
        store: TaskStore,
        *,
        allowed_dirs: list[Path],
        claude_bin: str = "claude",
        timeout_seconds: float = 900,
        announcer: Announcer | None = None,
        auto_mode: AutoMode | None = None,
        plan_mode: PlanMode | None = None,
        permission_timeout: float = PERMISSION_TIMEOUT_SECONDS,
    ) -> None:
        self._auto = auto_mode or AutoMode()
        self._plan = plan_mode or PlanMode()
        self._store = store
        self._allowed_dirs = allowed_dirs
        self._claude_bin = claude_bin
        self._timeout = timeout_seconds
        self._permission_timeout = permission_timeout
        self._announce = announcer
        self._current: Task | None = None
        self._pending: dict[str, _Pending] = {}
        # 保证同一时刻只跑一个任务。
        #
        # 注意它在等权限的整段时间里都握着——run_forever 因此领不到新任务。
        # 这是 M2 有意保留的现状（按会话并发是 M3 的事，那时才有"会话"这个
        # 单位）。不是死锁：approve/deny/choose 不走这把锁，它们只往 Future
        # 里塞一个结果。
        self._lock = asyncio.Lock()

    @property
    def current_task(self) -> Task | None:
        return self._current

    @property
    def auto_mode(self) -> AutoMode:
        return self._auto

    @property
    def plan_mode(self) -> PlanMode:
        return self._plan

    async def run_forever(self) -> None:
        log.info("任务执行器已启动", claude=self._claude_bin)
        while True:
            try:
                if not await self.run_once():
                    await asyncio.sleep(POLL_INTERVAL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("执行循环异常，稍后重试")
                await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def run_once(self) -> bool:
        """领一个任务跑完。队列为空返回 False。"""
        task = self._store.claim_next_queued()
        if task is None:
            return False
        await self._run_guarded(task)
        return True

    async def _run_guarded(self, task: Task) -> None:
        async with self._lock:
            self._current = task
            try:
                await self._execute(task)
            finally:
                self._current = None

    # ── 执行 ────────────────────────────────────────────

    async def _execute(self, task: Task) -> None:
        bound = log.bind(task=task.id, instruction=task.instruction[:80])
        bound.info("开始执行")

        try:
            workdir = resolve_workdir(task.workdir, self._allowed_dirs)
        except PolicyViolation as exc:
            bound.warning("拒绝执行：越过安全边界", error=str(exc))
            await self._announce_task(self._finish_failed(task, f"工作目录不被允许：{exc}"))
            return

        policy = ExecutionPolicy(
            workdir=workdir,
            allowed_dirs=tuple(
                p.expanduser() for p in (self._allowed_dirs or [workdir])
            ),
        )

        try:
            result = await run_task(
                task.instruction,
                policy,
                decide=self._make_decider(task),
                timeout=self._timeout,
                resume_session=task.session_id,
                plan_mode=self._plan.enabled,
                claude_bin=self._claude_bin,
                on_event=lambda kind, payload: self._store.append_event(
                    task.id, kind, payload
                ),
            )
        except ClaudeNotFound as exc:
            bound.error("找不到 claude 可执行文件", error=str(exc))
            await self._announce_task(self._finish_failed(task, str(exc)))
            return

        await self._settle(task, result)

    def _make_decider(self, task: Task):
        """造一个绑定到这个任务的权限决策函数，交给 runner 当回调。"""

        async def decide(request: ToolRequest) -> Decision:
            if self._auto.enabled:
                return self._auto_decide(request)
            return await self._ask_user(task, request)

        return decide

    def _auto_decide(self, request: ToolRequest) -> Decision:
        """auto 模式：灰区直接放行，岔路口让模型自己拍板。

        红线根本到不了这里——它在 ``disallowed_tools`` 和 PreToolUse hook 那两层
        就被挡掉了，auto 也批不掉。目录白名单同理。
        """
        if request.kind == KIND_CHOICE:
            log.info("自动模式：岔路口交给模型自决", question=request.question[:80])
            return Decision(allow=False, message=AUTO_CHOICE_MESSAGE)
        log.info("自动模式：直接放行", tool=request.tool_name, action=request.description[:80])
        return Decision(allow=True)

    async def _ask_user(self, task: Task, request: ToolRequest) -> Decision:
        """把任务停成「等用户拍板」，然后 await 一个 Future。

        整个等待期间模型还停在那次工具调用上，进程活着。用户按下按钮
        （或者 auto 被打开）之后 Future 解析，回调返回，**同一个进程从阻塞点
        继续**——这是整个 M2 存在的理由。
        """
        status = _KIND_STATUS[request.kind]
        fields = self._pause_fields(task, request)
        paused = self._store.transition(task.id, status, **fields)
        log.info(
            "任务待决策",
            task=task.id,
            kind=request.kind,
            tool=request.tool_name,
            action=request.description[:100],
        )
        await self._announce_task(paused)

        loop = asyncio.get_running_loop()
        pending = _Pending(request=request, future=loop.create_future())
        self._pending[task.id] = pending
        try:
            decision = await asyncio.wait_for(
                pending.future, timeout=self._permission_timeout
            )
        except asyncio.TimeoutError:
            log.warning("等授权超时，判定人不在", task=task.id, kind=request.kind)
            decision = Decision(allow=False, message=DENY_TIMEOUT_MESSAGE, interrupt=True)
        except asyncio.CancelledError:
            raise
        finally:
            self._pending.pop(task.id, None)

        # 无论批还是否，这一轮都要回到 running：模型接下来要么继续干活，
        # 要么读着拒绝理由改口，两种都不是"在等人"了。
        self._resume_running(task.id)
        return decision

    def _pause_fields(self, task: Task, request: ToolRequest) -> dict:
        """按停顿类型算出要写进任务的字段和那句播报稿。"""
        if request.kind == KIND_CONFIRM:
            return {
                "pending_action": request.description,
                "announcement": build_announcement(
                    instruction=task.instruction,
                    ok=False,
                    pending_action=request.description,
                ),
            }
        if request.kind == KIND_PLAN:
            plan_text = request.plan_text or ""
            return {
                "plan_text": plan_text,
                # 计划全文可能几百行，播报稿只念压缩版；按 7 听全文走
                # /tasks/{id} 的 plan_speech。
                "announcement": to_speech(plan_text) or "计划出好了，要我执行吗？",
            }
        # choice
        prompt = request.question
        if request.dropped:
            # 静默丢弃选项会让用户以为系统没听懂他的问题，必须念出来。
            prompt = f"{prompt}另外还有 {request.dropped} 个选项超过了按键上限，没能报出来。"
        return {
            "choice_options": list(request.options),
            "announcement": prompt,
        }

    def _resume_running(self, task_id: str) -> Task:
        """把一个在等人的任务放回 running。已经是 running 就原样返回。"""
        current = self._store.get(task_id)
        if current.status in WAITING_STATUSES:
            return self._store.transition(task_id, TaskStatus.RUNNING)
        return current

    # ── 收场 ────────────────────────────────────────────

    async def _settle(self, task: Task, result: RunResult) -> None:
        """把执行结果落成终态，并生成播报稿。

        比 M2 之前简单得多：三种停顿都已经在执行途中处理完了（它们不再是
        "这一轮的结局"，而是这一轮中间的几次暂停），所以这里只剩成功、
        失败、被用户掐掉三种。
        """
        if result.session_id:
            self._store.update_fields(task.id, session_id=result.session_id)

        # 停在等待态说明是被 deny(interrupt) 或超时掐掉的：先归位再落终态，
        # 状态机不允许从 needs_* 直接跳 done/failed。
        self._resume_running(task.id)

        if result.interrupted and not result.timed_out:
            updated = self._store.transition(
                task.id,
                TaskStatus.CANCELLED,
                announcement="好的，那件事就不做了。",
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            log.info("任务被用户中止", task=task.id)
        elif not result.ok:
            updated = self._finish_failed(task, result.error or "未知错误", result)
        else:
            announcement = build_announcement(
                instruction=task.instruction,
                ok=True,
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            updated = self._store.transition(
                task.id,
                TaskStatus.DONE,
                result_text=result.result_text,
                announcement=announcement,
                changed_files=result.changed_files,
            )
            log.info(
                "任务完成",
                task=task.id,
                changed=len(result.changed_files),
                cost=result.cost_usd,
                ms=result.duration_ms,
            )

        await self._announce_task(updated)

    def _finish_failed(
        self, task: Task, error: str, result: RunResult | None = None
    ) -> Task:
        announcement = build_announcement(
            instruction=task.instruction,
            ok=False,
            error=error,
            changed_files=result.changed_files if result else [],
        )
        log.warning("任务失败", task=task.id, error=error[:200])
        return self._store.transition(
            task.id,
            TaskStatus.FAILED,
            error=error,
            announcement=announcement,
            changed_files=result.changed_files if result else [],
        )

    async def _announce_task(self, task: Task) -> None:
        if self._announce is None:
            return
        try:
            await self._announce(task)
        except Exception:
            log.exception("回拨播报失败", task=task.id)

    # ── 按钮 ────────────────────────────────────────────

    def _resolve(self, task_id: str, decision: Decision) -> _Pending:
        """把一个决定塞进挂着的 Future。找不到或已解析就抛 ValueError。"""
        pending = self._pending.get(task_id)
        if pending is None or pending.future.done():
            raise ValueError(f"任务 {task_id} 现在没有在等决定")
        self._pending.pop(task_id, None)
        pending.future.set_result(decision)
        return pending

    async def approve(self, task_id: str, *, remember: bool = False) -> Task:
        """用户放行了这次工具调用（或批准了整份计划）。

        **不再起新进程。** M2 之前这里要算出"该放开哪些工具"再
        ``--resume`` 拉一个新的 claude，而那个新进程未必还会在同一个地方
        以同样方式再试——用户按下的"批准"到不了 claude。现在只是把一个
        Decision 塞进 Future，阻塞在回调里的那次调用立刻醒过来。

        ``remember`` 对应"本会话总是允许"：把 SDK 建议的权限规则回声回去，
        同类调用之后不再问。
        """
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")
        self._resolve(task_id, Decision(allow=True, remember=remember))
        log.info("用户放行", task=task_id, remember=remember)
        return self._resume_running(task_id)

    async def deny(self, task_id: str) -> Task:
        """用户否决。

        两种否决不一样，所以话也不一样：

        - **confirm** —— 只是不给这一个权限，任务继续跑。模型读到拒绝理由后
          换个办法或者如实说做不到，这正是 M2 想要的"改口而不是崩"。
        - **plan** —— 否的是整件事，``interrupt=True`` 直接掐掉这一轮，
          任务落 cancelled。
        """
        task = self._store.get(task_id)
        if task.status not in _APPROVABLE_STATUSES:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")

        is_plan = task.status is TaskStatus.NEEDS_PLAN
        self._resolve(
            task_id,
            Decision(
                allow=False,
                message=DENY_PLAN_MESSAGE if is_plan else DENY_CONFIRM_MESSAGE,
                interrupt=is_plan,
            ),
        )
        log.info("用户否决", task=task_id, plan=is_plan, action=task.pending_action)
        self._resume_running(task_id)
        # 话术必须区分这两种否决：confirm 的否决**不是终态**，任务还在跑，
        # 说"已经取消了"会让用户以为整个活黄了。两种情况的 announcement 都要
        # 在这里覆盖掉——否则 plan 那条会把刚才那份计划摘要再念一遍。
        return self._store.update_fields(
            task_id,
            announcement=(
                "好的，那份计划就不做了。"
                if is_plan
                else "好的，那个操作我不做，我看看还能怎么办。"
            ),
        )

    async def choose(self, task_id: str, index: int) -> Task:
        """按用户选的选项继续。``index`` 从 1 起，和电话上按的数字一致。"""
        task = self._store.get(task_id)
        if task.status is not TaskStatus.NEEDS_CHOICE:
            raise ValueError(f"{task_id} 不在等选择")
        if not 1 <= index <= len(task.choice_options):
            raise ValueError(f"只有 {len(task.choice_options)} 个选项")

        picked = task.choice_options[index - 1]
        self._resolve(task_id, Decision(allow=True, answer=picked))
        log.info("用户选择", task=task_id, 选了=picked)
        return self._resume_running(task_id)

    async def approve_all(self) -> list[Task]:
        """把所有挂着的 Future 一并解析掉。打开 auto 模式时调用。

        岔路口是唯一的例外：批量放行同样没有"选哪个选项"的信息，所以走 auto
        那条路——告诉模型没人可问、让它自己拍板，而不是替用户按一个键。
        """
        started: list[Task] = []
        for task_id in list(self._pending):
            try:
                pending = self._pending[task_id]
                if pending.request.kind == KIND_CHOICE:
                    self._resolve(task_id, Decision(allow=False, message=AUTO_CHOICE_MESSAGE))
                else:
                    self._resolve(task_id, Decision(allow=True))
                started.append(self._resume_running(task_id))
            except (ValueError, KeyError, InvalidTransition):
                # 状态在这中间变了（比如刚被否决），跳过就好
                continue
        if started:
            log.info("批量放行", count=len(started))
        return started

    async def shutdown(self) -> None:
        """进程退出前把挂着的请求都掐掉，别让 run_task 悬在那里。"""
        for task_id in list(self._pending):
            with contextlib.suppress(ValueError):
                self._resolve(
                    task_id,
                    Decision(allow=False, message="服务正在关闭", interrupt=True),
                )
