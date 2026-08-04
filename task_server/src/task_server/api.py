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
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from .config import settings
from .executor import TaskExecutor
from .store import Task, TaskNotFound, TaskStatus, TaskStore

log = structlog.get_logger(__name__)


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
        )


class SpokenReply(BaseModel):
    """给电话那头念的一句话，外加机器可读的上下文。"""

    spoken: str
    task_id: str | None = None
    status: str | None = None


def default_workdir() -> str:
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


def create_app(store: TaskStore, executor: TaskExecutor) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 上次退出时卡在 running 的任务先收尾，否则它们会永远悬着
        store.recover_orphans()
        worker = asyncio.create_task(executor.run_forever(), name="task-executor")
        log.info("task-server 已启动", db=str(store.db_path))
        try:
            yield
        finally:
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
        }

    @app.post("/tasks", response_model=SpokenReply)
    async def create_task(payload: CreateTask) -> SpokenReply:
        task = store.create(
            instruction=payload.instruction,
            workdir=payload.workdir or default_workdir(),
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

    @app.post("/tasks/{task_id}/approve", response_model=SpokenReply)
    async def approve(task_id: str) -> SpokenReply:
        _get(task_id)
        try:
            task = await executor.approve(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SpokenReply(
            spoken=task.announcement or "好的，我继续。",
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
