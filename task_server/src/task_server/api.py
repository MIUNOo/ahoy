"""task-server 的 HTTP 接口。

voice-gateway 是唯一的调用方，所以接口按「电话里能说出口的动作」来设计，
而不是按 CRUD：派活、问进度、口头放行或否决。

播报文案在这里就拼好（``spoken`` 字段），网关拿到直接念。把话术放在任务侧
是因为只有这里知道任务的完整上下文；网关只负责把字变成声音。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .config import settings
from .executor import TaskExecutor
from .policy import PolicyViolation, resolve_workdir
from .store import Task, TaskNotFound, TaskStatus, TaskStore, WAITING_STATUSES
from .summarize import PLAN_SPEECH_MAX_CHARS, to_speech

log = structlog.get_logger(__name__)


class ActiveProject:
    """当前在哪个项目上干活。

    电话那头说「补一下 README」时并不会说是哪个仓库的 README —— 这个由
    你在电脑上 ``cd`` 到哪里决定。开关脚本在启动时把当前目录设进来，
    之后派的活默认就落在那个项目里。

    **仍然受 ALLOWED_DIRS 约束**：设置时走和执行时同一套目录校验，
    换项目不等于放宽边界。
    """

    def __init__(self, state_file: Path | None = None) -> None:
        self._state_file = state_file
        self._path: Path | None = None
        self._load()

    @property
    def path(self) -> Path | None:
        return self._path

    def set(self, requested: str) -> Path:
        resolved = resolve_workdir(requested, settings.allowed_dir_list)
        self._path = resolved
        self._save(resolved)
        log.info("切换工作项目", path=str(resolved))
        return resolved

    def _load(self) -> None:
        """从上次的选择恢复。

        不持久化的话，服务一重启就回落到 ALLOWED_DIRS 的第一个目录 ——
        而那通常是所有项目的**父目录**。重启后忘了跑 phone.sh on 就派活，
        任务会落在父目录里，是个很隐蔽的坑。

        恢复时重新走一遍目录校验：.env 的白名单可能已经改了，上次记下的
        目录未必还在边界内。
        """
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            remembered = self._state_file.read_text(encoding="utf-8").strip()
        except OSError:
            return
        if not remembered:
            return
        try:
            self._path = resolve_workdir(remembered, settings.allowed_dir_list)
            log.info("恢复上次的工作项目", path=str(self._path))
        except PolicyViolation as exc:
            log.warning("上次的工作项目已不在白名单内，忽略", path=remembered, reason=str(exc))

    def _save(self, path: Path) -> None:
        if self._state_file is None:
            return
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(str(path), encoding="utf-8")
        except OSError as exc:
            log.warning("保存工作项目失败，重启后会丢", error=str(exc))


class CreateTask(BaseModel):
    instruction: str = Field(min_length=1)
    caller_id: str = "unknown"
    # 不传就用第一个白名单目录
    workdir: str | None = None


class TaskView(BaseModel):
    id: str
    status: str
    instruction: str
    announcement: str | None = None
    pending_action: str | None = None
    error: str | None = None
    announce_attempts: int = 0
    changed_files: list[str] = []
    # plan 模式下的完整计划正文。Task 6 的 /pending-decision 只给摘要
    # （念给用户的那句话），按 7 听全文要的是这个——没有为它专门开一条
    # 路由，/tasks/{id} 本来就是完整视图，缺的只是这一个字段。
    plan_text: str | None = None
    # 同一份计划，清理成能念的样子。
    #
    # 为什么在这一侧算而不是让网关自己清：``to_speech`` 住在 task-server 里，
    # 而网关是跑在 WSL 里的**另一个进程**，PYTHONPATH 只有 voice_gateway/src，
    # 根本 import 不到它。要么在网关里再抄一份那些正则（两份必然会漂），
    # 要么就在这里算好——而"播报文案在 task-server 拼好、网关只负责把字变成
    # 声音"本来就是这个接口既定的分工。plan_text 原文照旧返回，不动。
    plan_speech: str | None = None

    @classmethod
    def of(cls, task: Task) -> TaskView:
        return cls(
            id=task.id,
            status=str(task.status),
            instruction=task.instruction,
            announcement=task.announcement,
            pending_action=task.pending_action,
            error=task.error,
            announce_attempts=task.announce_attempts,
            changed_files=task.changed_files,
            plan_text=task.plan_text,
            plan_speech=(
                to_speech(task.plan_text, max_chars=PLAN_SPEECH_MAX_CHARS)
                if task.plan_text
                else None
            ),
        )


class SpokenReply(BaseModel):
    """给电话那头念的一句话，外加机器可读的上下文。"""

    spoken: str
    task_id: str | None = None
    status: str | None = None


def default_workdir(active: ActiveProject | None = None) -> str:
    """派活时不指定目录就用这个：优先当前项目，否则白名单第一个。"""
    if active is not None and active.path is not None:
        return str(active.path)
    dirs = settings.allowed_dir_list
    if not dirs:
        raise HTTPException(
            status_code=500, detail="未配置 ALLOWED_DIRS，拒绝执行任何任务"
        )
    return str(dirs[0])


def describe_active(tasks: list[Task]) -> str:
    """把当前任务状况说成一句人话。"""
    if not tasks:
        return "现在没有在跑的任务。"

    running = [t for t in tasks if t.status is TaskStatus.RUNNING]
    queued = [t for t in tasks if t.status is TaskStatus.QUEUED]
    waiting = [t for t in tasks if t.status is TaskStatus.NEEDS_CONFIRM]

    parts: list[str] = []
    if running:
        parts.append(f"正在做：{running[0].instruction}")
    if queued:
        parts.append(f"还有 {len(queued)} 个排队")
    if waiting:
        parts.append(f"{len(waiting)} 个等你确认")
    return "。".join(parts) + "。"


class SetProject(BaseModel):
    path: str = Field(min_length=1)


class SetAuto(BaseModel):
    # 不传就是切换（电话按 5 是切换语义）
    enabled: bool | None = None


class SetPlan(BaseModel):
    # 不传就是切换（电话按 4 是切换语义）
    enabled: bool | None = None


class ChooseOption(BaseModel):
    # 从 1 起，和电话上按的数字一致
    index: int


class ApproveScope(BaseModel):
    """批准的作用域。

    ``once``（默认，也是不带 body 时的行为）只放行阻塞着的这一次调用；
    ``session`` 对应"本会话总是允许"——把 SDK 建议的权限规则回声回去，
    同类调用之后不再问。电话侧目前只按 1（不带 body），所以默认必须是 once：
    "批准一次"绝不能悄悄变成"以后都别问我"。
    """

    scope: str = "once"


class TranscriptEventView(BaseModel):
    seq: int
    ts: str
    kind: str
    payload: dict[str, Any]


# 三种等待类状态到 /pending-decision 的 kind 字段的映射。
# 用字典而不是 if/elif 链是为了让"漏映射一种状态"在这里就是个 KeyError，
# 而不是悄悄退化成某个默认值把新状态的停顿吞掉。
_DECISION_KIND: dict[TaskStatus, str] = {
    TaskStatus.NEEDS_CONFIRM: "confirm",
    TaskStatus.NEEDS_PLAN: "plan",
    TaskStatus.NEEDS_CHOICE: "choice",
}


def create_app(
    store: TaskStore, executor: TaskExecutor, active: ActiveProject | None = None
) -> FastAPI:
    active = active or ActiveProject()
    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 上次退出时卡在 running 的任务先收尾，否则它们会永远悬着
        store.recover_orphans()
        worker = asyncio.create_task(executor.run_forever(), name="task-executor")
        log.info("task-server 已启动", db=str(store.db_path))
        try:
            yield
        finally:
            # 先把挂着的权限请求掐掉，否则 run_task 会一直悬在 await 上，
            # worker.cancel() 之后那次 SDK 调用也收不干净。
            await executor.shutdown()
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            store.close()

    app = FastAPI(title="Speech2agent task-server", lifespan=lifespan)

    def _get(task_id: str) -> Task:
        try:
            return store.get(task_id)
        except TaskNotFound:
            raise HTTPException(status_code=404, detail=f"没有编号为 {task_id} 的任务")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        current = executor.current_task
        return {
            "ok": True,
            "active": len(store.list_active()),
            "current": current.id if current else None,
            "project": str(active.path) if active.path else None,
        }

    @app.get("/project")
    async def get_project() -> dict[str, Any]:
        return {
            "path": str(active.path) if active.path else None,
            "fallback": default_workdir(active),
            "allowed": [str(p) for p in settings.allowed_dir_list],
        }

    @app.post("/project", response_model=SpokenReply)
    async def set_project(payload: SetProject) -> SpokenReply:
        """把后续派活的默认目录切到指定项目。

        走的是和执行时同一套目录校验 —— 换项目不等于放宽安全边界。
        """
        try:
            path = active.set(payload.path)
        except PolicyViolation as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return SpokenReply(spoken=f"好的，现在在 {path.name} 上工作。")

    @app.post("/tasks", response_model=SpokenReply)
    async def create_task(payload: CreateTask) -> SpokenReply:
        task = store.create(
            instruction=payload.instruction,
            workdir=payload.workdir or default_workdir(active),
            caller_id=payload.caller_id,
        )
        log.info("收到派活", task=task.id, caller=payload.caller_id)
        return SpokenReply(
            spoken="收到，我这就去办，完成之后回拨给你。",
            task_id=task.id,
            status=str(task.status),
        )

    @app.get("/tasks", response_model=list[TaskView])
    async def list_tasks() -> list[TaskView]:
        return [TaskView.of(t) for t in store.list_recent()]

    @app.get("/tasks/{task_id}", response_model=TaskView)
    async def get_task(task_id: str) -> TaskView:
        return TaskView.of(_get(task_id))

    @app.get("/status", response_model=SpokenReply)
    async def spoken_status() -> SpokenReply:
        """电话里问「现在在忙什么」时用。"""
        return SpokenReply(spoken=describe_active(store.list_active()))

    @app.get("/auto")
    async def get_auto() -> dict[str, Any]:
        return {"enabled": executor.auto_mode.enabled}

    @app.post("/auto", response_model=SpokenReply)
    async def set_auto(payload: SetAuto) -> SpokenReply:
        """开关自动批准。

        打开时把已经堆在队列里的待确认一并放行 —— 用户正是被堆积卡住的，
        逐个按 1 批准四五次不现实。

        auto 和 plan 互斥（AutoMode/PlanMode 已经用 excludes() 接好了联动
        本身），但联动只会悄悄把 plan 关掉——用户在电话里看不见屏幕，状态
        变化不说出来就等于没发生，所以这里要检查联动有没有真的触发，
        触发了就在播报里提一句。
        """
        plan_was_on = executor.plan_mode.enabled
        enabled = (
            executor.auto_mode.toggle()
            if payload.enabled is None
            else executor.auto_mode.set(payload.enabled)
        )
        if not enabled:
            return SpokenReply(spoken="自动批准已关闭，之后需要授权时我会先问你。")

        mutex_note = (
            "plan 模式已关。" if plan_was_on and not executor.plan_mode.enabled else ""
        )

        started = await executor.approve_all()
        if started:
            return SpokenReply(
                spoken=f"自动批准已打开，{mutex_note}顺便把等着的 {len(started)} 个任务都放行了，"
                "完成之后回拨给你。"
            )
        return SpokenReply(
            spoken=f"自动批准已打开，{mutex_note}之后需要授权我就直接执行，不再问你。"
        )

    @app.get("/plan")
    async def get_plan() -> dict[str, Any]:
        return {"enabled": executor.plan_mode.enabled}

    @app.post("/plan", response_model=SpokenReply)
    async def set_plan(payload: SetPlan) -> SpokenReply:
        """开关 plan 模式：打开后派活先出一份计划回拨念给你听，按 1 批准了
        才真正执行；关闭后派活直接动手。

        和 /auto 对称：互斥联动本身由 _Switch.excludes() 保证，这里只负责
        在触发联动时把它说出来。
        """
        auto_was_on = executor.auto_mode.enabled
        enabled = (
            executor.plan_mode.toggle()
            if payload.enabled is None
            else executor.plan_mode.set(payload.enabled)
        )
        if not enabled:
            return SpokenReply(spoken="plan 模式已关闭，之后派活会直接动手。")

        mutex_note = (
            "自动批准已关。" if auto_was_on and not executor.auto_mode.enabled else ""
        )
        return SpokenReply(
            spoken=f"plan 模式已开，{mutex_note}之后派活会先出计划念给你听，"
            "按 1 批准才会执行。"
        )

    @app.get("/pending-confirmation")
    async def pending_confirmation() -> dict[str, Any]:
        """最早那个在等口头放行的任务。

        待确认状态必须放在服务端。放在通话里的话，用户挂断后重新打进来就是
        一通新通话、一个新 router，「可以」永远匹配不到放行分支 —— 实测有四个
        任务因此卡死，用户说了确认也没人接。
        """
        waiting = store.list_by_status(TaskStatus.NEEDS_CONFIRM)
        if not waiting:
            return {"task_id": None, "count": 0}
        first = waiting[0]
        return {
            "task_id": first.id,
            "count": len(waiting),
            "instruction": first.instruction,
            "pending_action": first.pending_action,
            "spoken": first.announcement or "有个任务在等你确认。",
        }

    @app.get("/pending-decision")
    async def pending_decision() -> dict[str, Any]:
        """最早那个在等任何一种决定的任务：口头放行、批计划、还是选一个选项。

        统一入口是刻意的——网关不用先猜是哪种停顿，问一次就够，接口内部
        按状态分派成 kind。这里横跨三种等待态，所以用 ``WAITING_STATUSES``
        查而不是自己逐个列状态名：漏列一个就是一种停顿永远播报不出来，而
        ``WAITING_STATUSES`` 将来再加新状态时这里不用跟着改。
        """
        waiting = store.list_by_status(*WAITING_STATUSES)
        if not waiting:
            return {}
        first = waiting[0]
        kind = _DECISION_KIND[first.status]

        # dropped（因超过按键上限没能报出来的选项数）已经在执行器停下来的那一刻
        # 拼进 announcement 了——那时才是唯一知道它的地方。M2 之前这里要拿
        # extract_choice 把 result_text 重新解析一遍才能算出来，那套文本协议
        # 连同解析函数一起退役了。
        prompt = first.announcement or "有个任务在等你决定。"

        return {
            "kind": kind,
            "task_id": first.id,
            "prompt": prompt,
            "options": list(first.choice_options) if kind == "choice" else [],
            "count": len(waiting),
        }

    @app.post("/tasks/{task_id}/approve", response_model=SpokenReply)
    async def approve(task_id: str, payload: ApproveScope | None = None) -> SpokenReply:
        """放行阻塞着的那一次工具调用。

        body 可选：网关（电话按 1）不带 body，等价于 ``{"scope": "once"}``。
        """
        _get(task_id)
        try:
            task = await executor.approve(
                task_id, remember=(payload is not None and payload.scope == "session")
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        # 续跑是后台进行的，这里不能报"完成"，只能报"已经开始"
        return SpokenReply(
            spoken="好的，我继续做，完成之后回拨给你。",
            task_id=task.id,
            status=str(task.status),
        )

    @app.post("/tasks/{task_id}/deny", response_model=SpokenReply)
    async def deny(task_id: str) -> SpokenReply:
        _get(task_id)
        try:
            task = await executor.deny(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SpokenReply(
            spoken=task.announcement or "好的，已经取消了。",
            task_id=task.id,
            status=str(task.status),
        )

    @app.post("/tasks/{task_id}/choose", response_model=SpokenReply)
    async def choose(task_id: str, payload: ChooseOption) -> SpokenReply:
        """用户在电话上按数字键选了一个选项。

        ``executor.choose`` 对越界或状态不对抛 ``ValueError``——这里转成
        400 而不是走 approve/deny 那套 409：越界是用户按错了键，是客户端
        输入的问题，不是"服务器当下状态不允许这个操作"那种冲突。
        """
        _get(task_id)
        try:
            task = await executor.choose(task_id, payload.index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # 和 approve 一样，续跑是后台进行的，这里只能报"已经开始"
        return SpokenReply(
            spoken="好的，我继续做，完成之后回拨给你。",
            task_id=task.id,
            status=str(task.status),
        )

    @app.get("/tasks/{task_id}/transcript")
    async def transcript(task_id: str, after: int = 0) -> dict[str, Any]:
        """终端式 transcript：这个任务从头到尾发生了什么。

        ``after`` 是客户端已经拿到的最大 seq，只回它之后的几条——断线重连时
        就是靠它补齐漏掉的部分，不用整段重传。M2 只落库 + 读接口，
        M3 才把它转推到 WS。
        """
        _get(task_id)
        events = store.list_events(task_id, after=after)
        return {
            "task_id": task_id,
            "events": [
                TranscriptEventView(
                    seq=e.seq, ts=e.ts, kind=e.kind, payload=e.payload
                ).model_dump()
                for e in events
            ],
        }

    @app.get("/announcements", response_model=list[TaskView])
    async def pending_announcements() -> list[TaskView]:
        """已到可播报状态但还没回拨过的任务。"""
        return [TaskView.of(t) for t in store.pending_announcements()]

    @app.post("/tasks/{task_id}/announced", response_model=TaskView)
    async def mark_announced(task_id: str) -> TaskView:
        _get(task_id)
        return TaskView.of(store.mark_announced(task_id))

    @app.post("/tasks/{task_id}/announce-attempted", response_model=TaskView)
    async def record_attempt(task_id: str) -> TaskView:
        """记一次回拨尝试。次数持久化，网关重启也不会重新开始拨号。"""
        _get(task_id)
        return TaskView.of(store.record_announce_attempt(task_id))

    return app
