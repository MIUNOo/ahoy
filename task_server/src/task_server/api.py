# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 的 HTTP 接口。

voice-gateway 是唯一的调用方，所以接口按「电话里能说出口的动作」来设计，
而不是按 CRUD：派活、问进度、口头放行或否决。

播报文案在这里就拼好（``spoken`` 字段），网关拿到直接念。把话术放在任务侧
是因为只有这里知道任务的完整上下文；网关只负责把字变成声音。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .config import settings
from .events import EVENT_IMAGES, EVENT_MODE, EVENT_SESSION, sse_frame
from .executor import TaskExecutor
from .i18n import LANG_HEADER, LANG_ZH, is_en, localize_detail, normalize_lang, t
from .policy import PolicyViolation, resolve_workdir
from .store import (
    SOURCE_USER,
    Session,
    SessionNotFound,
    SessionStatus,
    Task,
    TaskNotFound,
    TaskStatus,
    TaskStore,
    WAITING_STATUSES,
)
from .images import (
    MAX_IMAGE_BYTES,
    MAX_THUMB_BYTES,
    ImageRejected,
    check_dimensions,
    decode_jpeg,
    delete_image,
    new_image_id,
    read_image,
    write_image,
)
from .progress import describe_session_progress
from .models import check_choice
from .providers import CLAUDE, CODEX, ProviderError, probe

# 本机登录、有「连接」按钮的两家（2026-11-15）。
LOCAL_IDS = (CLAUDE, CODEX)
from .summarize import plan_max_chars, to_speech

log = structlog.get_logger(__name__)

# ``/health`` 里的能力清单（2026-09-28 晚）。
#
# **为什么要它**：task-server 由 launchd 常驻，拉代码不会让它自己换新——
# 真机上就出过「网关已经会发 ``POST /sessions/{id}/cancel``、常驻的
# task-server 还是三天前起的那个」，按住打断一路 404，没人知道为什么。
# 网关和 Mac 控制台看这张表判断「任务服务是旧版，需要重启」。
#
# 规矩：**加了调用方要依赖的新接口 / 新语义，就往这里加一个名字**，不删旧的。
# 名字说的是能力，不是版本号——调用方关心的是「能不能打断」，不是「是不是 v7」。
CAPABILITIES: tuple[str, ...] = (
    # POST /tasks/{id}/cancel、POST /sessions/{id}/cancel（按住打断）
    "cancel",
    # POST /announcements/{id}/claim 的 preempt：持续通话里的连接抢下别人的租约
    "claim_preempt",
    # POST /tasks/{id}/announced?status=…：只销念的那一轮，状态已经变了就不销
    "announced_status",
    # 决定下来的那一刻推一条带 decision 的 task 事件（allow / deny / choice / auto /
    # cancel），task 事件带 announced；收场时先推 task 再推会话 idle（2026-09-29）。
    # 网关据此当场撤回正在念的「要你批准」、汇报马上要念时不闪「在听你说」。
    "decision_events",
    # 自动批准 / plan 开关切换时推一条 mode 事件 {auto_approve, plan}（2026-09-30）。
    # App 会话页的「自动」切换按钮靠它在通话内外都跟服务端对齐。
    "mode_events",
    # GET /sessions/{id}/progress：按 3 听进度只看这一个会话（2026-10-01）。
    "session_progress",
    # POST /sessions/{id}/reports/seen：App 上已经显示过的汇报记成已读，不再回拨
    # （2026-10-05）；unread_reports 只数汇报，不再数「要你批准」。
    "reports_seen",
    # POST/DELETE /sessions/{id}/pin、POST /sessions/{id}/unarchive、
    # DELETE /sessions/{id}?stop=true；会话视图带 pinned（2026-10-05）。
    "session_pin",
    # 多接口（2026-11-05）：GET/PUT /providers…、POST /sessions 带 provider、
    # 会话视图带 provider / provider_name。网关据此决定要不要给 App 转接口列表。
    "providers",
    # 选模型和强度（2026-11-14）：GET /providers/{id}/models、POST /sessions 带 model / effort、
    # PUT /sessions/{id}/model、会话视图带 model / model_label / effort / effort_label。
    "session_model",
    # 本机登录的一键连接（2026-11-15，local_cli.py）：GET /providers 里 claude / codex 带 local
    # （在哪、版本、登没登、连接进度），POST/DELETE /providers/{id}/login，POST /providers/redetect。
    "local_login",
    # 英文支持（2026-11-28，docs/2026-11-28-英文支持.md）：认请求头 X-Speech-Lang: en（回话、
    # 进度说英文）和 POST /tasks 的 lang（播报稿、权限描述、模型的总结要求都按任务的语言）。
    "lang_en",
)

# 进程启动时刻（墙钟）。和 CAPABILITIES 一起回答「这个进程是什么时候的代码」。
STARTED_AT = time.time()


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
    # 不传就落"最近活跃"的会话，一个都没有就自动新建 —— 这是电话入口
    # （和还没发过 session_open 的 App）的默认行为，见 resolve_session。
    session_id: str | None = None
    # 把这个会话「待发」的图片一起带上（2026-11-01）。网关只在 App 那条路（带了
    # session_id）上传 true；老网关不带这个字段 = 不带图，图片留着等下一句。
    # 老 task-server 不认这个字段——pydantic 默认忽略多余字段，派活照常。
    attach_images: bool = False
    # 用户的语言（2026-11-28，英文支持）：``en`` 时播报稿、权限描述、给模型的总结要求都换
    # 英文，存在任务上。不传 = 看请求头 ``X-Speech-Lang``，再没有就是中文（老网关）。
    lang: str | None = Field(default=None, max_length=16)


class UploadImage(BaseModel):
    """``POST /sessions/{id}/images``：客户端处理好的 JPEG（原图 + 缩略图），base64。"""

    data: str
    thumb: str
    width: int
    height: int


class CreateSession(BaseModel):
    workdir: str | None = None
    title: str = ""
    # 钉哪家 AI 接口（2026-11-05）。不传 = 默认那家（控制台设的，没设就是 Claude）。
    # 老网关不带这个字段，照旧。
    provider: str | None = None
    # 选的模型 / 强度（2026-11-14）。不传 / 空 = 这家的默认。
    model: str | None = Field(default=None, max_length=128)
    effort: str | None = Field(default=None, max_length=16)


class SessionModel(BaseModel):
    """会话里换模型 / 强度（2026-11-14）。两个都是整份：空 / None = 回到默认。"""

    model: str | None = Field(default=None, max_length=128)
    effort: str | None = Field(default=None, max_length=16)


class UpdateProvider(BaseModel):
    """Mac 控制台改一家接口的非机密配置。**没有 key 字段**——Key 由 Mac App 直接写钥匙串。"""

    model: str | None = Field(default=None, max_length=128)
    base_url: str | None = Field(default=None, max_length=512)
    name: str | None = Field(default=None, max_length=64)
    vision: bool | None = None


class SetDefaultProvider(BaseModel):
    provider: str = Field(min_length=1, max_length=32)


class RenameSession(BaseModel):
    title: str = Field(min_length=1)


class PermissionDecision(BaseModel):
    """App 按钮对一条权限请求的答复。

    ``allow_always`` 对应"本会话总是允许"，落到 executor 的
    ``approve(remember=True)`` —— 把 SDK 建议的权限规则回声回去。
    """

    decision: str = Field(pattern="^(allow|deny|allow_always)$")


class PermissionAnswer(BaseModel):
    # 序号（从 1 起，和电话按键一致）或者选项原文，两种都认
    choice: int | str


class AnnounceClaim(BaseModel):
    """谁要认领，租多久。"""

    owner: str = Field(min_length=1, max_length=64)
    ttl: float = Field(default=90.0, gt=0, le=600)
    # 抢占：别人的租约还没到期也拿过来（2026-09-28 晚）。只给「用户此刻就在
    # App 的持续通话里」用——那时这条播报就该在通话里当场念，SIP 进程那边
    # 拿着租约去拨一个没注册的分机，只会让它晚 90 秒、甚至改成来电。
    preempt: bool = False


class ReportsSeen(BaseModel):
    """App 把会话的 transcript 显示到了第几条（2026-10-05）。"""

    upto_seq: int = Field(ge=0)


class ReportsSeenResult(BaseModel):
    """这次新记成已读的任务。"""

    marked: list[str]


class AnnounceClaimResult(BaseModel):
    granted: bool
    owner: str


class AnnounceClaims:
    """「这一轮谁负责通知用户」的租约表。

    小到不值得单开一个模块，也不该进 store —— 它不是需要跨重启活着的状态
    （见 ``claim_announcement`` 的注释）。单调时钟，不受系统改时间影响。
    """

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._held: dict[str, tuple[str, float]] = {}

    def owner(self, task_id: str) -> str | None:
        held = self._held.get(task_id)
        if held is None or held[1] <= self._clock():
            return None
        return held[0]

    def claim(self, task_id: str, owner: str, ttl: float, *, preempt: bool = False) -> bool:
        current = self.owner(task_id)
        if current is not None and current != owner and not preempt:
            return False
        if current is not None and current != owner:
            log.info("播报租约被抢占", task=task_id, 原持有=current, 新持有=owner)
        # 同一个 owner 再来是续租：它还在负责这一条（比如正等着 App 接听），
        # 不该在租约到期的那一刻被自己的下一轮判为"抢不到"。
        self._held[task_id] = (owner, self._clock() + ttl)
        return True


class SessionView(BaseModel):
    id: str
    title: str
    workdir: str
    claude_session_id: str | None = None
    status: str
    created_at: str
    last_active_at: str
    archived: bool = False
    # 置顶（2026-10-05）。排序在 App 那头做（置顶的在前），这里只给事实。
    pinned: bool = False
    pinned_at: str | None = None
    # 列表页那两个红点的原料（M5）。挂着的权限请求活在执行器内存里、未销账的
    # 播报要跨表数 tasks，所以两个都由 TaskExecutor.session_payload 算好——
    # 这里只声明形状，别在 SessionView 里自己去查。
    pending_permissions: int = 0
    unread_reports: int = 0
    # 钉在哪家 AI 接口上（2026-11-05）。老会话 = claude。
    provider: str = "claude"
    provider_name: str = "Claude"
    # 模型和强度（2026-11-14，见 models.session_model_view）。
    model: str | None = None
    model_label: str = ""
    model_custom: bool = False
    effort: str | None = None
    effort_label: str = ""
    effort_supported: bool = False


class TaskView(BaseModel):
    id: str
    status: str
    instruction: str
    # 每个任务必属一个会话（M3）。回拨播报要带着它，App 收到才知道该打开哪一页。
    session_id: str | None = None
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
    # 派这个活时用户的语言（2026-11-28）：网关推 Bark 通知时按它说话。
    lang: str = LANG_ZH

    @classmethod
    def of(cls, task: Task) -> TaskView:
        return cls(
            id=task.id,
            status=str(task.status),
            instruction=task.instruction,
            session_id=task.session_id,
            announcement=task.announcement,
            pending_action=task.pending_action,
            error=task.error,
            announce_attempts=task.announce_attempts,
            changed_files=task.changed_files,
            plan_text=task.plan_text,
            lang=task.lang,
            plan_speech=(
                to_speech(task.plan_text, max_chars=plan_max_chars(task.lang), lang=task.lang)
                if task.plan_text
                else None
            ),
        )


class SpokenReply(BaseModel):
    """给电话那头念的一句话，外加机器可读的上下文。"""

    spoken: str
    task_id: str | None = None
    status: str | None = None
    # 这个活落在哪个会话里。网关不指定会话时靠它知道服务端替它选了哪个。
    session_id: str | None = None
    # 跟着这句话发出去的图片（2026-11-01）：``[{id, width, height}]``，没带图是空列表。
    images: list[dict[str, Any]] = Field(default_factory=list)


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


def describe_active(tasks: list[Task], lang: str = LANG_ZH) -> str:
    """把当前任务状况说成一句人话。"""
    if not tasks:
        return t("no_running", lang)

    running = [x for x in tasks if x.status is TaskStatus.RUNNING]
    queued = [x for x in tasks if x.status is TaskStatus.QUEUED]
    waiting = [x for x in tasks if x.status is TaskStatus.NEEDS_CONFIRM]

    parts: list[str] = []
    if running:
        parts.append(t("status_running", lang, instruction=running[0].instruction))
    if queued:
        parts.append(t("status_queued", lang, count=len(queued)))
    if waiting:
        parts.append(t("status_waiting", lang, count=len(waiting)))
    if is_en(lang):
        return ". ".join(parts) + "."
    return "。".join(parts) + "。"


def request_lang(
    x_speech_lang: str | None = Header(default=None, alias=LANG_HEADER),
) -> str:
    """这次请求的人用什么语言（2026-11-28）。网关只在英文时带这个头；没带 = 中文。"""
    return normalize_lang(x_speech_lang)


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
    # 按会话读时要知道这条是哪个任务的（一个会话有很多轮）
    task_id: str | None = None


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
    claims = AnnounceClaims()
    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # 上次退出时卡在 running 的任务先收尾，否则它们会永远悬着
        store.recover_orphans()
        # 会话状态同理：进程一死，"在跑"和"等你批准"都不再成立（挂着的
        # Future 随进程没了），留着只会让 App 列表页上挂一排假的圆点。
        for session in store.list_sessions(include_archived=True):
            if session.status is not SessionStatus.IDLE:
                store.update_session(session.id, status=SessionStatus.IDLE)
        worker = asyncio.create_task(executor.run_forever(), name="task-executor")
        log.info("task-server 已启动", db=str(store.db_path))
        try:
            yield
        finally:
            # 先把挂着的权限请求掐掉，否则 run_task 会一直悬在 await 上，
            # worker.cancel() 之后那次 SDK 调用也收不干净。
            await executor.shutdown()
            # 还开着的「连接」登录进程一起关掉（2026-11-15）。
            local = getattr(executor.providers, "local", None)
            if local is not None:
                with contextlib.suppress(Exception):
                    await local.close()
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            store.close()

    app = FastAPI(title="Speech2agent task-server", lifespan=lifespan)

    def _get(task_id: str, lang: str = LANG_ZH) -> Task:
        try:
            return store.get(task_id)
        except TaskNotFound:
            raise HTTPException(status_code=404, detail=t("task_not_found", lang, task_id=task_id))

    def _get_session(session_id: str, lang: str = LANG_ZH) -> Session:
        try:
            return store.get_session(session_id)
        except SessionNotFound:
            raise HTTPException(
                status_code=404, detail=t("session_not_found", lang, session_id=session_id)
            )

    def resolve_session(session_id: str | None, workdir: str | None) -> Session:
        """派活时决定这个活归哪个会话。

        三条规则，按顺序：指定了就用指定的；没指定就落**最近活跃**的会话；
        一个会话都没有就新建一个。第二条是电话入口的默认行为——那条路上没有
        选会话的 UI，"接着刚才那件事聊"是唯一说得通的默认，也让网关现有的
        调用（不带 session_id）不改也能跑。
        """
        if session_id:
            return _get_session(session_id)
        latest = store.latest_active_session()
        if latest is not None:
            return latest
        # 一个会话都没有时自动建的那个也用默认接口（2026-11-05）；默认那家用不了就退回 Claude。
        try:
            provider = executor.providers.resolve_for_new_session(None)
        except ProviderError:
            provider = None
        return store.create_session(workdir or default_workdir(active), provider=provider)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        # M3 起执行器是按会话并发的，"当前任务"这个单数说法不成立了。
        # current 保留成列表形状，别让调用方以为还是那个单个 id。
        running = executor.active_tasks
        return {
            "ok": True,
            # 调用方靠它判断「这个常驻进程是不是旧代码、要不要重启」。
            "capabilities": list(CAPABILITIES),
            "started_at": int(STARTED_AT),
            "uptime_seconds": max(0, int(time.time() - STARTED_AT)),
            "active": len(store.list_active()),
            "current": [t.id for t in running],
            "sessions": len(store.list_sessions()),
            "running_sessions": executor.active_sessions,
            "project": str(active.path) if active.path else None,
        }

    # ── 会话 ────────────────────────────────────────────

    @app.get("/sessions", response_model=list[SessionView])
    async def list_sessions(include_archived: bool = False) -> list[SessionView]:
        """会话列表，最近活跃的排前面 —— App 首页那一屏。"""
        return [
            SessionView(**payload)
            for payload in executor.session_payloads(
                store.list_sessions(include_archived=include_archived)
            )
        ]

    @app.post("/sessions", response_model=SessionView)
    async def create_session(payload: CreateSession) -> SessionView:
        """新开一个会话。不传 workdir 就用「当前项目」。

        目录走和执行时同一套校验：新开会话不等于放宽边界。
        """
        requested = payload.workdir or default_workdir(active)
        try:
            workdir = resolve_workdir(requested, settings.allowed_dir_list)
        except PolicyViolation as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        # 接口在建的这一刻钉死（2026-11-05）。没填好 Key 的不让建：建出来第一句话就失败。
        try:
            provider = await asyncio.to_thread(
                executor.providers.resolve_for_new_session, payload.provider
            )
            model, effort = check_choice(
                provider, executor.providers.name_of(provider), payload.model, payload.effort
            )
        except ProviderError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        session = store.create_session(
            str(workdir), payload.title, provider=provider, model=model, effort=effort
        )
        executor.bus.publish(EVENT_SESSION, executor.session_payload(session))
        return SessionView(**executor.session_payload(session))

    @app.get("/sessions/{session_id}", response_model=SessionView)
    async def get_session(session_id: str) -> SessionView:
        return SessionView(**executor.session_payload(_get_session(session_id)))

    @app.patch("/sessions/{session_id}", response_model=SessionView)
    async def rename_session(session_id: str, payload: RenameSession) -> SessionView:
        _get_session(session_id)
        # 用户起的名字：概括出来的标题以后不再顶掉它（2026-11-08）。
        session = store.update_session(session_id, title=payload.title, title_source=SOURCE_USER)
        executor.bus.publish(EVENT_SESSION, executor.session_payload(session))
        return SessionView(**executor.session_payload(session))

    @app.put("/sessions/{session_id}/model", response_model=SessionView)
    async def set_session_model(session_id: str, payload: SessionModel) -> SessionView:
        """会话里换模型 / 强度（2026-11-14）。**接口不能换**（钉死的），模型和强度能。

        正在跑的那一轮不受影响：执行器每轮开跑时现读库，所以从下一句起生效。
        """
        session = _get_session(session_id)
        try:
            model, effort = check_choice(
                session.provider,
                executor.providers.name_of(session.provider),
                payload.model,
                payload.effort,
            )
        except ProviderError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        updated = store.update_session(session_id, model=model, effort=effort)
        log.info("会话换模型 / 强度", session=session_id, model=model, effort=effort)
        return _publish_session_view(updated)

    def _publish_session_view(session: Session) -> SessionView:
        """会话的某个标记变了：推一条会话事件（所有设备立刻跟上），再原样回给调用方。"""
        payload = executor.session_payload(session)
        executor.bus.publish(EVENT_SESSION, payload)
        return SessionView(**payload)

    @app.delete("/sessions/{session_id}", response_model=SessionView)
    async def archive_session(session_id: str, stop: bool = False) -> SessionView:
        """归档，**不物理删**。

        transcript 和任务历史都留着：会话是用户在手机上认得的那个对象，
        "收起来"和"抹掉发生过的事"不是一回事，而后者不可逆。

        ``stop=true``（2026-10-05）：先停掉这个会话里在跑、在等批准、在排队的活
        （和按住打断同一条路：在跑的停在当前这一步，等批准的按拒绝收尾，不回拨），
        再归档。App 归档一个忙着的会话时总是带它——归档进去还在后台跑、或者
        卡在一条列表里看不见的「要你批准」上，都不是用户想要的。不带就是老语义：
        只收起来，活照跑。
        """
        _get_session(session_id)
        if stop:
            stopped = await executor.cancel_session(session_id)
            if stopped:
                log.info("归档前先停掉会话里的活", session=session_id, tasks=[t.id for t in stopped])
        return _publish_session_view(store.archive_session(session_id))

    @app.post("/sessions/{session_id}/unarchive", response_model=SessionView)
    async def unarchive_session(session_id: str) -> SessionView:
        """取消归档（2026-10-05）：回到列表里，transcript 原样都在。"""
        _get_session(session_id)
        return _publish_session_view(store.unarchive_session(session_id))

    @app.post("/sessions/{session_id}/pin", response_model=SessionView)
    async def pin_session(session_id: str) -> SessionView:
        """置顶（2026-10-05）。重复置顶是幂等的。"""
        _get_session(session_id)
        return _publish_session_view(store.pin_session(session_id))

    @app.delete("/sessions/{session_id}/pin", response_model=SessionView)
    async def unpin_session(session_id: str) -> SessionView:
        """取消置顶（2026-10-05）。"""
        _get_session(session_id)
        return _publish_session_view(store.unpin_session(session_id))

    @app.get("/sessions/{session_id}/transcript")
    async def session_transcript(session_id: str, after: int = 0) -> dict[str, Any]:
        """按会话聚合的 transcript：这条对话里所有任务的事件，一条流。

        不用重排——``seq`` 本来就是按会话编的（见 store.TranscriptEvent），
        ``after`` 是客户端已经拿到的最大 seq，断线重连补齐就靠它。
        """
        _get_session(session_id)
        events = store.list_session_events(session_id, after=after)
        return {
            "session_id": session_id,
            "events": [
                TranscriptEventView(
                    seq=e.seq, ts=e.ts, kind=e.kind, payload=e.payload, task_id=e.task_id
                ).model_dump()
                for e in events
            ],
        }

    @app.get("/sessions/{session_id}/diffs/{diff_id}")
    async def session_diff(
        session_id: str, diff_id: str, lang: str = Depends(request_lang)
    ) -> dict[str, Any]:
        """一次文件改动的完整 diff（2026-10-02）。

        transcript 里的 ``file_diff`` / ``change_summary`` 只带摘要和十几行预览，
        App 点「全屏查看」才来取全文——几千行的 diff 不该随每一次重连补齐整段
        重传。敏感、二进制、太大的文件从来没存过完整 diff，这里一律 404。

        ``rows`` 的每一行是 ``[kind, old_no, new_no, text]``，见 :mod:`task_server.diffs`。
        """
        _get_session(session_id)
        found = store.get_diff(session_id, diff_id)
        if found is None:
            raise HTTPException(status_code=404, detail=t("diff_gone", lang))
        summary = found["summary"]
        return {
            "session_id": session_id,
            "diff_id": diff_id,
            "task_id": found["task_id"],
            "path": summary.get("path", ""),
            "name": summary.get("name", ""),
            "dir": summary.get("dir", ""),
            "change": summary.get("change", "modified"),
            "added": summary.get("added", 0),
            "removed": summary.get("removed", 0),
            "notebook": bool(summary.get("notebook")),
            "truncated": bool(summary.get("truncated")),
            "omitted_rows": int(summary.get("omitted_rows") or 0),
            "rows": found["rows"],
        }

    # ── 图片（2026-11-01，见 images.py）─────────────────

    def _images_root() -> Path:
        root = store.images_dir
        if root is None:
            raise HTTPException(status_code=503, detail="这个任务服务没有存图片的地方")
        return root

    def _pending_view(session_id: str) -> list[dict[str, Any]]:
        return [image.ref() for image in store.pending_images(session_id)]

    def _publish_pending(session_id: str) -> list[dict[str, Any]]:
        """「待发」变了：推一条 ``images`` 事件，所有看着这个会话的设备的托盘跟着变。"""
        pending = _pending_view(session_id)
        executor.bus.publish(EVENT_IMAGES, {"session_id": session_id, "images": pending})
        return pending

    @app.post("/sessions/{session_id}/images")
    async def upload_image(
        session_id: str, payload: UploadImage, lang: str = Depends(request_lang)
    ) -> dict[str, Any]:
        """传一张图挂到会话上「待发」。回 ``{image: {id, width, height}, pending: [...]}``。

        超过 4 张 409，不是图 / 太大 422——``detail`` 是一句中文，网关原样给 App。
        """
        session = _get_session(session_id)
        # 看不了图的接口（2026-11-05）：传的时候就拒，别等发出去了才悄悄丢。
        if session.provider and not executor.providers.vision_of(session.provider):
            name = executor.providers.name_of(session.provider)
            raise HTTPException(
                status_code=422,
                detail=t("no_vision_upload", lang, name=name),
            )
        root = _images_root()
        try:
            width, height = check_dimensions(payload.width, payload.height)
            full = decode_jpeg(payload.data, limit=MAX_IMAGE_BYTES, what="图片")
            thumb = decode_jpeg(payload.thumb, limit=MAX_THUMB_BYTES, what="缩略图")
        except ImageRejected as exc:
            raise HTTPException(status_code=422, detail=localize_detail(str(exc), lang))
        image_id = new_image_id()
        # 先占位再写文件：满了的话一个字节都不落盘。
        try:
            store.add_pending_image(session_id, image_id, width, height, len(full))
        except ImageRejected as exc:
            raise HTTPException(status_code=409, detail=localize_detail(str(exc), lang))
        try:
            await asyncio.to_thread(write_image, root, session_id, image_id, full, thumb)
        except OSError as exc:
            store.discard_pending_image(session_id, image_id)
            log.warning("图片落盘失败", session=session_id, image=image_id, error=str(exc))
            raise HTTPException(status_code=500, detail="图片存不下来（磁盘写不进去）")
        log.info("收到一张待发图片", session=session_id, image=image_id,
                 width=width, height=height, bytes=len(full))
        return {
            "image": {"id": image_id, "width": width, "height": height},
            "pending": _publish_pending(session_id),
        }

    @app.get("/sessions/{session_id}/images")
    async def list_pending_images(session_id: str) -> dict[str, Any]:
        """这个会话此刻「待发」的图（App 进会话页 / 重连时对一次托盘）。"""
        _get_session(session_id)
        return {"session_id": session_id, "pending": _pending_view(session_id)}

    @app.delete("/sessions/{session_id}/images/{image_id}")
    async def discard_image(
        session_id: str, image_id: str, lang: str = Depends(request_lang)
    ) -> dict[str, Any]:
        """托盘上点 ✕：删掉一张待发的（文件一起删）。已经发出去的不让删（409）。"""
        _get_session(session_id)
        root = _images_root()
        if not store.discard_pending_image(session_id, image_id):
            if store.get_image(session_id, image_id) is not None:
                raise HTTPException(status_code=409, detail=t("image_sent_already", lang))
            # 已经不在了也算删成功（两台设备同时点 ✕）：回当前的托盘。
            return {"session_id": session_id, "pending": _pending_view(session_id)}
        await asyncio.to_thread(delete_image, root, session_id, image_id)
        log.info("删掉一张待发图片", session=session_id, image=image_id)
        return {"session_id": session_id, "pending": _publish_pending(session_id)}

    @app.get("/sessions/{session_id}/images/{image_id}")
    async def get_image(
        session_id: str, image_id: str, variant: str = "thumb", lang: str = Depends(request_lang)
    ) -> dict[str, Any]:
        """取一张图（缩略图 / 原图），base64。transcript 和托盘里的缩略图、点开看大图都走它。

        走 JSON + base64 而不是直接回 image/jpeg：网关拿到就原样塞进 WS 文本帧，
        不用再编码一次，和 diff 那对帧一个样子。
        """
        _get_session(session_id)
        root = _images_root()
        image = store.get_image(session_id, image_id)
        thumb = variant != "full"
        raw = (
            await asyncio.to_thread(read_image, root, session_id, image_id, thumb=thumb)
            if image is not None
            else None
        )
        if image is None or raw is None:
            raise HTTPException(status_code=404, detail=t("image_gone", lang))
        return {
            "session_id": session_id,
            "image_id": image_id,
            "variant": "thumb" if thumb else "full",
            "width": image.width,
            "height": image.height,
            "data": base64.b64encode(raw).decode("ascii"),
        }

    # ── AI 接口（2026-11-05，见 providers.py）──────────────
    #
    # 这几个接口**一个字节的 Key 都不收、不回**：Key 由 Mac App 直接写进登录钥匙串，
    # 这里只读。task-server 只听 127.0.0.1（.env.example 的 TASK_SERVER_HOST）。

    def _providers_view() -> dict[str, Any]:
        registry = executor.providers
        local = getattr(registry, "local", None)
        rows = []
        for p in registry.all():
            row = p.view()
            # 2026-11-15：Claude / Codex 这两行多带一个 local（命令行在哪、登没登、连接进度）。
            if local is not None and p.id in LOCAL_IDS:
                row["local"] = local.view(p.id)
            rows.append(row)
        return {"default": registry.default_id, "providers": rows}

    def _local_or_404(provider_id: str):
        local = getattr(executor.providers, "local", None)
        if local is None or provider_id not in LOCAL_IDS:
            raise HTTPException(status_code=404, detail="这一家不是本机登录的，没有「连接」")
        return local

    @app.get("/providers")
    async def list_providers(available: bool = False) -> dict[str, Any]:
        """所有接口（Mac 控制台那一页），或 ``available=true`` 只要填好了的（新建会话页）。

        后者网关转给手机：只有 id / 名字 / 看不看图，别的都不给。
        """
        registry = executor.providers
        if available:
            rows = await asyncio.to_thread(registry.available)
            return {
                "default": registry.default_id,
                "providers": [{"id": p.id, "name": p.name, "vision": p.vision} for p in rows],
            }
        return await asyncio.to_thread(_providers_view)

    @app.get("/providers/{provider_id}/models")
    async def list_provider_models(provider_id: str, refresh: bool = False) -> dict[str, Any]:
        """这家有哪些模型、每个模型有哪几档强度（2026-11-14，见 models.ModelCatalog）。

        能在线拿就在线拿（缓存 10 分钟，``refresh=true`` 现拿），拿不到给内置的——
        这个接口本身不因为那家连不上而失败。"""
        if refresh:
            executor.models.forget(provider_id)
        try:
            return await executor.models.list_models(provider_id)
        except ProviderError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.put("/providers/{provider_id}")
    async def update_provider(provider_id: str, payload: UpdateProvider) -> dict[str, Any]:
        """改模型名 / 自定义的地址和名字。Mac App 存完 Key 也会空调一次，让「填没填」立刻刷新。"""
        try:
            executor.providers.update(
                provider_id,
                model=payload.model,
                base_url=payload.base_url,
                name=payload.name,
                vision=payload.vision,
            )
        except ProviderError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return await asyncio.to_thread(_providers_view)

    @app.post("/providers/redetect")
    async def redetect_providers() -> dict[str, Any]:
        """「重新检测」：claude / codex 在哪、什么版本、登没登，全部现查（2026-11-15）。"""
        local = getattr(executor.providers, "local", None)
        if local is not None:
            local.redetect()
        executor.providers.forget_key_cache()
        return await asyncio.to_thread(_providers_view)

    @app.post("/providers/{provider_id}/login")
    async def start_provider_login(provider_id: str) -> dict[str, Any]:
        """「连接」：起官方登录命令（它自己开浏览器）。马上返回，进度靠 ``GET /providers`` 轮询。"""
        local = _local_or_404(provider_id)
        await local.start_login(provider_id)
        return await asyncio.to_thread(_providers_view)

    @app.delete("/providers/{provider_id}/login")
    async def cancel_provider_login(provider_id: str) -> dict[str, Any]:
        local = _local_or_404(provider_id)
        await local.cancel_login(provider_id)
        return await asyncio.to_thread(_providers_view)

    @app.post("/providers/default")
    async def set_default_provider(payload: SetDefaultProvider) -> dict[str, Any]:
        try:
            await asyncio.to_thread(executor.providers.set_default, payload.provider)
        except ProviderError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return await asyncio.to_thread(_providers_view)

    @app.post("/providers/{provider_id}/test")
    async def test_provider(provider_id: str) -> dict[str, Any]:
        """[测试]：真发一个 max_tokens=1 的请求，回 ``{ok, message}``（message 是中文）。"""
        if provider_id != CLAUDE:
            executor.providers.forget_key_cache(provider_id)
        try:
            executor.providers.get(provider_id)
        except ProviderError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        ok, message = await probe(executor.providers, provider_id)
        return {"provider": provider_id, "ok": ok, "message": message}

    @app.get("/project")
    async def get_project() -> dict[str, Any]:
        return {
            "path": str(active.path) if active.path else None,
            "fallback": default_workdir(active),
            "allowed": [str(p) for p in settings.allowed_dir_list],
        }

    @app.post("/project", response_model=SpokenReply)
    async def set_project(payload: SetProject, lang: str = Depends(request_lang)) -> SpokenReply:
        """把后续派活的默认目录切到指定项目。

        走的是和执行时同一套目录校验 —— 换项目不等于放宽安全边界。
        """
        try:
            path = active.set(payload.path)
        except PolicyViolation as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        return SpokenReply(spoken=t("project_switched", lang, name=path.name))

    @app.post("/tasks", response_model=SpokenReply)
    async def create_task(payload: CreateTask, lang: str = Depends(request_lang)) -> SpokenReply:
        session = resolve_session(payload.session_id, payload.workdir)
        # 请求体里的 lang 优先（它跟着这一单存进任务），没有再看请求头（2026-11-28）。
        lang = normalize_lang(payload.lang) if payload.lang else lang
        task = store.create(
            instruction=payload.instruction,
            # 会话固定 workdir，派活时传来的那个只在"这一单要新建会话"时用得上
            workdir=session.workdir,
            caller_id=payload.caller_id,
            session_id=session.id,
            lang=lang,
        )
        # 带上「待发」的图（2026-11-01）。和 store.create 之间**没有 await**：执行器
        # 跑在同一个事件循环里，领到这个任务、去读它的图之前，这里一定已经挂好了。
        attached = (
            store.attach_pending_images(session.id, task.id) if payload.attach_images else []
        )
        log.info("收到派活", task=task.id, session=session.id, caller=payload.caller_id,
                 images=len(attached))
        if attached:
            _publish_pending(session.id)
        # 会话可能刚被自动起名，推的是更新后的那份
        executor.bus.publish(
            EVENT_SESSION, executor.session_payload(store.get_session(session.id))
        )
        return SpokenReply(
            spoken=t("dispatched", lang),
            task_id=task.id,
            status=str(task.status),
            session_id=session.id,
            images=[image.ref() for image in attached],
        )

    @app.get("/tasks", response_model=list[TaskView])
    async def list_tasks() -> list[TaskView]:
        return [TaskView.of(t) for t in store.list_recent()]

    @app.get("/tasks/{task_id}", response_model=TaskView)
    async def get_task(task_id: str) -> TaskView:
        return TaskView.of(_get(task_id))

    @app.get("/sessions/{session_id}/progress")
    async def session_progress(session_id: str, lang: str = Depends(request_lang)) -> dict[str, Any]:
        """按 3 听进度（2026-10-01 第九轮）：**只看这一个会话**。

        ``/status`` 是全局的，多会话时「正在做」可能是别的会话的活。这里回答
        这个会话在干什么、干了多久、刚才那一步、有没有等你的事；别的会话在等
        你的只报个数。话术见 :mod:`task_server.progress`。
        """
        _get_session(session_id, lang)
        tasks = store.list_session_tasks(session_id)
        running = next((t for t in tasks if t.status is TaskStatus.RUNNING), None)
        last_step = store.last_event(running.id, "tool_use") if running else None
        others = sum(
            1
            for t in store.list_by_status(*WAITING_STATUSES)
            if t.session_id != session_id
        )
        progress = describe_session_progress(
            tasks, last_step=last_step, others_waiting=others, lang=lang
        )
        return {
            "spoken": progress.spoken,
            "state": progress.state,
            "task_id": progress.task_id,
            "status": progress.status,
            "waiting_kind": progress.waiting_kind,
            "others_waiting": progress.others_waiting,
            "session_id": session_id,
        }

    @app.get("/status", response_model=SpokenReply)
    async def spoken_status(lang: str = Depends(request_lang)) -> SpokenReply:
        """电话里问「现在在忙什么」时用。"""
        return SpokenReply(spoken=describe_active(store.list_active(), lang))

    def publish_modes() -> None:
        """两个开关切完之后的真实值推一条 ``mode`` 事件（2026-09-30）。

        App 会话页的「自动」是个切换按钮，按下去要一直保持按下的样子——它得在
        通话内外都知道服务端此刻开没开，而不是只在通话状态栏里顺带报一下。
        谁切的都推（本机、通话里按 5、别的设备），开关互斥的联动也一起带上。
        """
        executor.bus.publish(
            EVENT_MODE,
            {"auto_approve": executor.auto_mode.enabled, "plan": executor.plan_mode.enabled},
        )

    @app.get("/auto")
    async def get_auto() -> dict[str, Any]:
        return {"enabled": executor.auto_mode.enabled}

    @app.post("/auto", response_model=SpokenReply)
    async def set_auto(payload: SetAuto, lang: str = Depends(request_lang)) -> SpokenReply:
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
        # 先推开关事件、再放行堆着的请求：App 上的按钮要在「批掉了哪几个」
        # 那串事件之前就变成按下的样子。
        publish_modes()
        if not enabled:
            return SpokenReply(spoken=t("auto_off", lang))

        mutex_note = (
            t("auto_on_plan_off", lang) if plan_was_on and not executor.plan_mode.enabled else ""
        )

        started = await executor.approve_all()
        if started:
            return SpokenReply(
                spoken=t("auto_on_released", lang, note=mutex_note, count=len(started))
            )
        return SpokenReply(spoken=t("auto_on", lang, note=mutex_note))

    @app.get("/plan")
    async def get_plan() -> dict[str, Any]:
        return {"enabled": executor.plan_mode.enabled}

    @app.post("/plan", response_model=SpokenReply)
    async def set_plan(payload: SetPlan, lang: str = Depends(request_lang)) -> SpokenReply:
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
        publish_modes()
        if not enabled:
            return SpokenReply(spoken=t("plan_off", lang))

        mutex_note = (
            t("plan_on_auto_off", lang) if auto_was_on and not executor.auto_mode.enabled else ""
        )
        return SpokenReply(spoken=t("plan_on", lang, note=mutex_note))

    @app.get("/pending-confirmation")
    async def pending_confirmation(lang: str = Depends(request_lang)) -> dict[str, Any]:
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
            "spoken": first.announcement or t("waiting_confirm", lang),
        }

    @app.get("/pending-decision")
    async def pending_decision(lang: str = Depends(request_lang)) -> dict[str, Any]:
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
        prompt = first.announcement or t("waiting_decision", lang)

        return {
            "kind": kind,
            "task_id": first.id,
            "prompt": prompt,
            "options": list(first.choice_options) if kind == "choice" else [],
            "count": len(waiting),
        }

    @app.post("/tasks/{task_id}/approve", response_model=SpokenReply)
    async def approve(
        task_id: str, payload: ApproveScope | None = None, lang: str = Depends(request_lang)
    ) -> SpokenReply:
        """放行阻塞着的那一次工具调用。

        body 可选：网关（电话按 1）不带 body，等价于 ``{"scope": "once"}``。
        """
        _get(task_id, lang)
        try:
            task = await executor.approve(
                task_id, remember=(payload is not None and payload.scope == "session")
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        # 续跑是后台进行的，这里不能报"完成"，只能报"已经开始"
        return SpokenReply(
            spoken=t("continuing", lang),
            task_id=task.id,
            status=str(task.status),
        )

    @app.post("/tasks/{task_id}/deny", response_model=SpokenReply)
    async def deny(task_id: str, lang: str = Depends(request_lang)) -> SpokenReply:
        _get(task_id, lang)
        try:
            task = await executor.deny(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SpokenReply(
            spoken=task.announcement or t("deny_announcement", lang),
            task_id=task.id,
            status=str(task.status),
        )

    # ── 打断（2026-09-28）──────────────────────────────

    @app.post("/tasks/{task_id}/cancel", response_model=SpokenReply)
    async def cancel_task(task_id: str, lang: str = Depends(request_lang)) -> SpokenReply:
        """用户按住说话打断：停下这个任务。

        在跑的用 Agent SDK 的 ``interrupt()`` 让模型停在当前这一步（不硬杀
        进程）；在等批准的，挂着的权限请求判为拒绝并清掉；排队的直接取消。
        落 cancelled、**不回拨**，会话保持可继续（下一条指令 resume 同一段
        对话）。返回时在跑的那种可能还没收场——收场是异步的，几百毫秒内。
        """
        _get(task_id, lang)
        try:
            task = await executor.cancel(task_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SpokenReply(
            spoken=t("cancel_announcement", lang), task_id=task.id, status=str(task.status)
        )

    @app.post("/sessions/{session_id}/cancel", response_model=SpokenReply)
    async def cancel_session(session_id: str, lang: str = Depends(request_lang)) -> SpokenReply:
        """按会话打断：网关只知道这条连接绑着哪个会话，不知道此刻是哪个任务。

        没有在做的事也回 200（``task_id`` 为空）：按下打断和任务恰好做完撞在
        一起是常事，那不是错误。
        """
        _get_session(session_id, lang)
        stopped = await executor.cancel_session(session_id)
        if not stopped:
            return SpokenReply(spoken=t("nothing_to_stop", lang), session_id=session_id)
        first = stopped[0]
        return SpokenReply(
            spoken=t("cancel_announcement", lang),
            task_id=first.id,
            status=str(first.status),
            session_id=session_id,
        )

    @app.post("/tasks/{task_id}/choose", response_model=SpokenReply)
    async def choose(
        task_id: str, payload: ChooseOption, lang: str = Depends(request_lang)
    ) -> SpokenReply:
        """用户在电话上按数字键选了一个选项。

        ``executor.choose`` 对越界或状态不对抛 ``ValueError``——这里转成
        400 而不是走 approve/deny 那套 409：越界是用户按错了键，是客户端
        输入的问题，不是"服务器当下状态不允许这个操作"那种冲突。
        """
        _get(task_id, lang)
        try:
            task = await executor.choose(task_id, payload.index)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        # 和 approve 一样，续跑是后台进行的，这里只能报"已经开始"
        return SpokenReply(
            spoken=t("continuing", lang),
            task_id=task.id,
            status=str(task.status),
        )

    # ── 权限：App 按钮的路径 ─────────────────────────────

    @app.get("/permissions")
    async def list_permissions() -> dict[str, Any]:
        """此刻挂着的所有权限请求。App 一连上来就要看到它们（红点）。"""
        return {"requests": executor.pending_requests}

    @app.post("/permissions/{request_id}", response_model=SpokenReply)
    async def decide_permission(
        request_id: str, payload: PermissionDecision, lang: str = Depends(request_lang)
    ) -> SpokenReply:
        """按 ``request_id`` 答一条权限请求。

        和电话路径（``/tasks/{id}/approve|deny``）打的是**同一个** Future，
        谁先答算谁的：第二个到的会拿到 409，而不是把这个决定悄悄应用到下一个
        权限点上。这条路的价值在"不用先知道是哪个任务"——App 的按钮就长在
        那一行请求上。
        """
        try:
            task = await executor.decide_request(request_id, payload.decision)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return SpokenReply(
            # 拒绝 = 任务终止（2026-09-29），不能再说「我继续做」。
            spoken=(
                task.announcement or t("deny_announcement", lang)
                if payload.decision == "deny"
                else t("continuing", lang)
            ),
            task_id=task.id,
            status=str(task.status),
            session_id=task.session_id,
        )

    @app.post("/permissions/{request_id}/answer", response_model=SpokenReply)
    async def answer_permission(
        request_id: str, payload: PermissionAnswer, lang: str = Depends(request_lang)
    ) -> SpokenReply:
        """回答 agent 的多选提问（AskUserQuestion）。

        ``choice`` 是序号或选项原文——手机上点的是文字，电话上按的是数字。
        越界是"用户点错了"，所以是 400；请求已经不在等了才是 409。
        """
        try:
            executor.request(request_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        try:
            task = await executor.answer_request(request_id, payload.choice)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return SpokenReply(
            spoken=t("continuing", lang),
            task_id=task.id,
            status=str(task.status),
            session_id=task.session_id,
        )

    # ── 事件流 ──────────────────────────────────────────

    @app.get("/events")
    async def events(after: int = 0) -> StreamingResponse:
        """SSE：transcript / session / permission_request / task 四类事件。

        **不用轮询**。权限请求是阻塞着一个进程在等人，多一秒轮询间隔就是模型
        多停一秒；transcript 要逐条滚，轮询出来的是一卡一卡的。网关订一条，
        扇给所有 App 连接；断了带 ``after=<global_seq>`` 回来补齐。

        补不齐时（缺的那段已经被挤出缓冲）会先收到一条 ``reset``，那是让客户端
        重新拉全量，而不是假装补齐了——默默漏事件会让会话页永远停在一个不存在
        的状态上。
        """

        async def stream() -> AsyncIterator[bytes]:
            async with executor.bus.subscribe(after) as feed:
                # 先给一个当前位置，客户端可以立刻记下断线重连用的游标
                yield b": connected\n\n"
                async for event in feed:
                    yield sse_frame(event)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            # 关掉中间层缓冲，否则事件会被攒着一起发，实时就没了
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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
    async def mark_announced(task_id: str, status: str | None = None) -> TaskView:
        """销账：这一轮的播报已经念给人听了。

        ``status``（可选，2026-09-28 晚）：念的是哪一轮。任务此刻已经不在这个
        状态了就**不销**——真机上一条「要你批准」念了 34 秒，念到一半用户在
        屏幕上点了拒绝、任务接着跑完落 done，念完那一下销账把 done 的汇报也
        一并吞了，那条结果再也没念。不带 ``status`` 的老调用照旧无条件销。
        """
        _get(task_id)
        return TaskView.of(store.mark_announced(task_id, expect_status=status))

    @app.post("/sessions/{session_id}/reports/seen", response_model=ReportsSeenResult)
    async def reports_seen(session_id: str, payload: ReportsSeen) -> ReportsSeenResult:
        """App 说「这个会话我已经显示到 ``upto_seq`` 了」（2026-10-05）。

        文字已经全在屏幕上的汇报（做完了 / 出错了）记成已读：``unread_reports``
        不再数它们，分发器也不再为它们响铃、回拨、推 Bark——用户已经看见了。
        「要你批准」不动：看过不算处理。

        谁算「在看」由 App 判断（前台、会话页开着、不在持续通话里）；网关在有
        连接正在持续通话时不转发这一帧——通话里的汇报照常当场念。
        """
        try:
            store.get_session(session_id)
        except SessionNotFound as exc:
            raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}") from exc
        marked = executor.mark_reports_seen(session_id, payload.upto_seq)
        return ReportsSeenResult(marked=[t.id for t in marked])

    @app.post("/tasks/{task_id}/announce-attempted", response_model=TaskView)
    async def record_attempt(task_id: str) -> TaskView:
        """记一次回拨尝试。次数持久化，网关重启也不会重新开始拨号。"""
        _get(task_id)
        return TaskView.of(store.record_announce_attempt(task_id))

    @app.post("/announcements/{task_id}/claim", response_model=AnnounceClaimResult)
    async def claim_announcement(
        task_id: str, payload: AnnounceClaim
    ) -> AnnounceClaimResult:
        """认领一条播报：这一轮由我负责通知用户，别人别插手（M6）。

        **为什么需要它**：双入口期有两个网关进程在轮询同一个队列（launchd 的
        SIP 网关和 ws_server），它们会在同一轮里各自拉到完整队列，然后同时
        通知——手机响两次，或者一边响铃一边打电话。``announce-attempted``
        挡不住：那是"事后记账"，两边都会记，都会继续。

        **租约而不是锁**：持有者崩了就没人来解锁，那条播报会被永久锁死。
        默认 90 秒到期自动释放，比网关侧 120 秒的冷却短一档，所以放弃的那个
        进程下一轮自然把机会让出来。同一个 owner 再来是续租，不是抢占。

        只活在内存里，不落库：进程一重启，"谁在负责哪条"这件事本来就不成立
        了（正在等接听的那个 Future 也没了），留着过期的持有者只会挡住新
        进程。
        """
        _get(task_id)
        granted = claims.claim(task_id, payload.owner, payload.ttl, preempt=payload.preempt)
        return AnnounceClaimResult(
            granted=granted, owner=claims.owner(task_id) or payload.owner
        )

    return app
