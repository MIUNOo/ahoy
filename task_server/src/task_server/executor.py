"""后台任务执行器。

从队列里领任务、跑 ``claude -p``、把结果落成终态，并生成可朗读的播报稿。

三条出路：

- **成功** —— 落 ``done``，播报稿来自 Claude 自己写的口语总结。
- **需要授权** —— Claude 按约定停下来请求许可（见 :mod:`task_server.policy`），
  落 ``needs_confirm`` 并保存 session_id，等电话里口头放行后 ``--resume`` 续跑。
- **失败** —— 落 ``failed``，播报稿说清失败原因而不是丢一句"出错了"。

三种情况都会触发回拨：前两者告诉用户结果，第三者请求决策。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog

from .policy import ExecutionPolicy, PolicyViolation, find_dangerous, resolve_workdir
from .runner import ClaudeNotFound, RunResult, run_task
from .runtime_state import AutoMode
from .store import Task, TaskStatus, TaskStore
from .summarize import build_announcement

log = structlog.get_logger(__name__)

# 队列空时的轮询间隔。任务由电话触发，频率很低，不值得为它引入消息队列。
POLL_INTERVAL_SECONDS = 1.0

# 同一个任务最多被批准几轮。超过就判定它自己解决不了，如实告诉用户，
# 而不是无休止地回拨请求授权。
MAX_APPROVAL_ROUNDS = 2

# 放行危险操作时临时追加的工具权限。按类别授予而不是全开，
# 用户放行的是"删文件"，不该顺带把 git push 也放开。
ESCALATION_TOOLS: dict[str, tuple[str, ...]] = {
    "递归或强制删除文件": ("Bash(rm *)",),
    "推送到远端仓库": ("Bash(git push *)",),
    "丢弃本地改动": ("Bash(git reset *)",),
    "清除未跟踪文件": ("Bash(git clean *)",),
    "对外发起网络请求": ("Bash(curl *)", "Bash(wget *)", "WebFetch"),
    "修改文件权限": ("Bash(chmod *)", "Bash(chown *)"),
    "发布软件包": ("Bash(npm publish *)", "Bash(pip *)"),
}

Announcer = Callable[[Task], Awaitable[None]]


# 放行时一律授予的 shell 权限。
#
# 卡住 Claude 的往往**不是**危险操作，而是一条普通命令不在白名单里 ——
# 实测有个任务反复要求运行 python build_resume.py，那既不是删除也不是推送，
# 匹配不到任何危险模式，于是放行后什么权限都没多给，续跑照样被拒，
# 转回来再问一次，无限循环（描述里写着"命令行权限已连续三次被拒绝"）。
#
# 用户听完描述说了"批准"，意思就是"去执行你说的那件事"。逐条解析自然语言
# 里的命令太脆弱，所以这一轮续跑直接放开 shell。目录白名单依然生效，
# 放开的也只是这一次续跑。
APPROVAL_SHELL = ("Bash",)


def escalation_for(pending_action: str) -> tuple[str, ...]:
    """根据待确认动作的描述，推出该放开哪些工具。

    在通用 shell 之外，再按描述里识别出的危险类别补上对应工具 —— 这样
    ``Bash`` 之外的东西（比如 WebFetch）也能被正确授予。
    """
    tools: list[str] = list(APPROVAL_SHELL)
    for description in find_dangerous(pending_action):
        tools.extend(ESCALATION_TOOLS.get(description, ()))
    return tuple(dict.fromkeys(tools))


class TaskExecutor:
    """串行执行任务队列。

    刻意不做并发：一个人用电话派活，同时跑多个任务只会让回拨播报互相打架，
    也更难判断"现在到底在干什么"。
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
    ) -> None:
        self._auto = auto_mode or AutoMode()
        self._store = store
        self._allowed_dirs = allowed_dirs
        self._claude_bin = claude_bin
        self._timeout = timeout_seconds
        self._announce = announcer
        self._current: Task | None = None
        # 保证同一时刻只跑一个任务。轮询循环和口头放行是两条独立的入口，
        # 没有这把锁它们会并发跑 claude，回拨播报也会互相抢线。
        self._lock = asyncio.Lock()
        self._background: set[asyncio.Task] = set()

    @property
    def current_task(self) -> Task | None:
        return self._current

    @property
    def auto_mode(self) -> AutoMode:
        return self._auto

    async def wait_idle(self) -> None:
        """等所有后台续跑结束。给测试和优雅退出用。"""
        while self._background:
            await asyncio.gather(*tuple(self._background), return_exceptions=True)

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

    async def _run_guarded(self, task: Task, *, escalations: tuple[str, ...] = ()) -> None:
        async with self._lock:
            self._current = task
            try:
                await self._execute(task, escalations=escalations)
            finally:
                self._current = None

    async def _execute(self, task: Task, *, escalations: tuple[str, ...] = ()) -> None:
        bound = log.bind(task=task.id, instruction=task.instruction[:80])
        bound.info("开始执行")

        try:
            workdir = resolve_workdir(task.workdir, self._allowed_dirs)
        except PolicyViolation as exc:
            bound.warning("拒绝执行：越过安全边界", error=str(exc))
            self._finish_failed(task, f"工作目录不被允许：{exc}")
            return

        session_id = task.session_id
        while True:
            policy = ExecutionPolicy(workdir=workdir, escalations=escalations)
            try:
                result = await run_task(
                    task.instruction,
                    policy,
                    claude_bin=self._claude_bin,
                    timeout=self._timeout,
                    resume_session=session_id,
                )
            except ClaudeNotFound as exc:
                bound.error("找不到 claude 可执行文件", error=str(exc))
                self._finish_failed(task, str(exc))
                return

            if not (result.is_blocked and self._auto.enabled):
                break

            # 自动批准：不回拨询问，直接放宽权限就地续跑。
            # 死循环保护照样生效 —— 否则 auto 模式下一个解决不了的任务会
            # 无限重跑，而每一轮都是一次完整的 claude 调用。
            current = self._store.record_approval(task.id)
            if current.approval_rounds > MAX_APPROVAL_ROUNDS:
                bound.warning("自动批准已达上限，停止重试", rounds=current.approval_rounds)
                break

            bound.info(
                "自动批准并续跑",
                round=current.approval_rounds,
                action=(result.needs_confirmation or "")[:80],
            )
            escalations = tuple(
                dict.fromkeys(
                    escalations + escalation_for(result.needs_confirmation or "")
                )
            )
            session_id = result.session_id or session_id

        await self._settle(task, result)

    async def _settle(self, task: Task, result: RunResult) -> None:
        """把执行结果落成状态，并生成播报稿。"""
        if result.session_id:
            self._store.update_fields(task.id, session_id=result.session_id)

        if result.is_blocked:
            # 反复索要授权是死循环的征兆：用户已经批准、权限也放开了，Claude
            # 却还在要。再问下去只是一遍遍打扰，不如如实告诉用户做不到。
            # 实测碰到过连问三次的（描述里写着"命令行权限已连续三次被拒绝"）。
            current = self._store.get(task.id)
            if current.approval_rounds >= MAX_APPROVAL_ROUNDS:
                log.warning(
                    "批准后仍反复索要授权，判定为无法完成",
                    task=task.id,
                    rounds=current.approval_rounds,
                    action=result.needs_confirmation,
                )
                updated = self._finish_failed(
                    task,
                    f"批准之后仍然执行不了：{result.needs_confirmation}",
                    result,
                )
                if self._announce:
                    try:
                        await self._announce(updated)
                    except Exception:
                        log.exception("回拨播报失败", task=task.id)
                return

            announcement = build_announcement(
                instruction=task.instruction,
                ok=False,
                pending_action=result.needs_confirmation or "",
            )
            updated = self._store.transition(
                task.id,
                TaskStatus.NEEDS_CONFIRM,
                pending_action=result.needs_confirmation,
                announcement=announcement,
                result_text=result.result_text,
                changed_files=result.changed_files,
            )
            log.info("任务待授权", task=task.id, action=result.needs_confirmation)
        elif result.ok:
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
            log.info("任务完成", task=task.id, changed=len(result.changed_files))
        else:
            updated = self._finish_failed(task, result.error or "未知错误", result)

        if self._announce:
            try:
                await self._announce(updated)
            except Exception:
                log.exception("回拨播报失败", task=task.id)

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

    # ── 口头确认 ────────────────────────────────────────

    async def approve(self, task_id: str) -> Task:
        """用户在电话里放行了危险操作，带着放宽的权限续跑。

        **立刻返回，续跑放到后台。** 之前是同步等 ``_execute`` 跑完 —— 而那是
        一次完整的 claude 调用，可能好几分钟。结果电话那头按了 1 之后什么都
        听不到，客户端 30 秒超时报错，用户以为没按上又按了几次。
        跑完的结果会照常走回拨播报。
        """
        task = self._store.get(task_id)
        if task.status is not TaskStatus.NEEDS_CONFIRM:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")

        escalations = escalation_for(task.pending_action or "")
        self._store.record_approval(task_id)
        log.info("用户放行", task=task_id, tools=escalations)
        running = self._store.transition(task_id, TaskStatus.RUNNING)

        job = asyncio.create_task(
            self._run_guarded(running, escalations=escalations),
            name=f"approve-{task_id}",
        )
        # 留一个强引用，否则任务可能被垃圾回收掉
        self._background.add(job)
        job.add_done_callback(self._background.discard)
        return running

    async def approve_all(self) -> list[Task]:
        """把当前所有等确认的任务一并放行。

        打开 auto 模式时调用 —— 用户之前正是被堆积的待确认卡住的，
        逐个按 1 批准四五次不现实。
        """
        waiting = self._store.list_by_status(TaskStatus.NEEDS_CONFIRM)
        started: list[Task] = []
        for task in waiting:
            try:
                started.append(await self.approve(task.id))
            except ValueError:
                # 状态在这中间变了（比如刚被否决），跳过就好
                continue
        if started:
            log.info("批量放行", count=len(started))
        return started

    async def deny(self, task_id: str) -> Task:
        """用户否决了，任务就此中止。"""
        task = self._store.get(task_id)
        if task.status is not TaskStatus.NEEDS_CONFIRM:
            raise ValueError(f"任务 {task_id} 当前不在等待确认（{task.status}）")
        log.info("用户否决", task=task_id, action=task.pending_action)
        return self._store.transition(
            task_id,
            TaskStatus.CANCELLED,
            announcement="好的，已经取消了。",
        )
