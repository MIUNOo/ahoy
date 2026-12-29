# SPDX-License-Identifier: AGPL-3.0-only
"""task-server 的 HTTP 客户端。

网关和 task-server 同机（macOS），走 127.0.0.1。

**命名**：task-server 的 Session 在网关这边一律叫 ``agent_session``。网关自己
的 ``session.py`` / ``CallSession`` 说的是「一通电话」，两个"session"撞在一起
会让每一处 ``session_id`` 都要先猜是哪一种。变量名、字段名、日志键都用
``agent_session``，没有例外。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog

from .i18n import LANG_EN, LANG_HEADER, LANG_ZH, is_en, normalize_lang, t
from .logredact import said

log = structlog.get_logger(__name__)


class TaskServerError(Exception):
    """task-server 调用失败。``status_code`` 是 HTTP 状态码；连不上时是 None。"""

    def __init__(
        self, message: str, *, status_code: int | None = None, body: dict | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        # 4xx 响应体解析出来的 JSON（选项目，2026-11-28）：task-server 的错误体是
        # ``{detail, code, ...}``，``str(exc)`` 里的文本只留 200 字，带 code 的字段靠这个拿。
        self.body = body


# 按住打断停任务失败时给 App 横幅的人话（2026-09-28 晚）。
#
# 404 单独说：那几乎一定是常驻的 task-server 还是没有取消接口的旧代码（真机上
# 就是这样——进程三天前起的，接口是今天才加的），重启一下就好，而用户自己
# 能在 Mac 控制台上点。
INTERRUPT_NEEDS_RESTART = t("interrupt_needs_restart", LANG_ZH)
INTERRUPT_UNREACHABLE = t("interrupt_unreachable", LANG_ZH)
INTERRUPT_FAILED = t("interrupt_failed", LANG_ZH)


def interrupt_failure_message(exc: BaseException, lang: str = LANG_ZH) -> str:
    """「按住打断：停任务失败」→ 一句人话（中文 / 英文）。不把 HTTP 原文交给用户。"""
    if isinstance(exc, TaskServerError):
        if exc.status_code == 404:
            return t("interrupt_needs_restart", lang)
        if exc.status_code is None:
            return t("interrupt_unreachable", lang)
    return t("interrupt_failed", lang)


def _error_body(response: httpx.Response) -> dict | None:
    try:
        body = response.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) else None


def _json(text: str) -> dict:
    """SSE 的 data 字段。解析失败不该掀翻整条流——漏一条事件比断线好。"""
    try:
        parsed = json.loads(text)
    except ValueError:
        log.warning("事件流里有一条不是合法 JSON", raw=said(text, 120))
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True, slots=True)
class SpokenReply:
    spoken: str
    task_id: str | None = None
    status: str | None = None
    # 服务端把这个活落在了哪个 agent 会话里。不指定会话派活时靠它知道答案。
    agent_session_id: str | None = None
    # 跟着这句话发出去的图片（2026-11-01）：``({id, width, height}, ...)``。老
    # task-server 不回这个字段，就是空的。
    images: tuple = ()

    @classmethod
    def of(cls, data: dict) -> SpokenReply:
        images = data.get("images")
        return cls(
            spoken=data.get("spoken") or "",
            task_id=data.get("task_id"),
            status=data.get("status"),
            agent_session_id=data.get("session_id"),
            images=tuple(i for i in images if isinstance(i, dict)) if isinstance(images, list) else (),
        )


@dataclass(frozen=True, slots=True)
class AgentSession:
    """task-server 那边的一条 Claude 对话。

    网关不解释它，只转发给 App —— 会话列表页要的字段就是这些。
    """

    id: str
    title: str
    workdir: str
    status: str
    last_active_at: str = ""
    claude_session_id: str | None = None
    archived: bool = False
    # 置顶（2026-10-05）。App 拿它把会话固定在列表最上面。
    pinned: bool = False
    # 列表页红点的两个原料（M5）。网关一样不解释它们，原样转发给 App ——
    # 少转一个，App 就得为每个会话再问一次服务端，而列表页是打开就要看的第一屏。
    pending_permissions: int = 0
    unread_reports: int = 0
    # 钉在哪家 AI 接口上（2026-11-05，多接口）。老 task-server 不报 = None，转给 App 时
    # 就不带这两个键，App 那一行不显示接口名。
    provider: str | None = None
    provider_name: str | None = None
    # 模型和强度（2026-11-14，选模型和强度）。老 task-server 不报 = model 为 None，转给 App
    # 时就不带这几个键，会话页顶上不出那颗胶囊。
    model: str | None = None
    model_label: str = ""
    model_custom: bool = False
    effort: str | None = None
    effort_label: str = ""
    effort_supported: bool = False

    @classmethod
    def of(cls, row: dict) -> AgentSession:
        return cls(
            id=row["id"],
            title=row.get("title") or "",
            workdir=row.get("workdir") or "",
            status=row.get("status") or "idle",
            last_active_at=row.get("last_active_at") or "",
            claude_session_id=row.get("claude_session_id"),
            archived=bool(row.get("archived")),
            pinned=bool(row.get("pinned")),
            pending_permissions=int(row.get("pending_permissions") or 0),
            unread_reports=int(row.get("unread_reports") or 0),
            provider=row.get("provider") or None,
            provider_name=row.get("provider_name") or None,
            model=row.get("model") or None,
            model_label=str(row.get("model_label") or ""),
            model_custom=bool(row.get("model_custom")),
            effort=row.get("effort") or None,
            effort_label=str(row.get("effort_label") or ""),
            effort_supported=bool(row.get("effort_supported")),
        )

    def as_dict(self) -> dict:
        row = {
            "id": self.id,
            "title": self.title,
            "workdir": self.workdir,
            "status": self.status,
            "last_active_at": self.last_active_at,
            "archived": self.archived,
            "pinned": self.pinned,
            "pending_permissions": self.pending_permissions,
            "unread_reports": self.unread_reports,
        }
        if self.provider:
            row["provider"] = self.provider
            row["provider_name"] = self.provider_name or self.provider
        if self.model:
            row["model"] = self.model
            row["model_label"] = self.model_label or self.model
            row["model_custom"] = self.model_custom
            row["effort"] = self.effort
            row["effort_label"] = self.effort_label
            row["effort_supported"] = self.effort_supported
        return row


@dataclass(frozen=True, slots=True)
class ServerEvent:
    """SSE 上的一条事件。

    ``seq`` 是断线重连的游标：断了带 ``after=seq`` 回来，服务端补齐这之后的。
    ``type`` 是 transcript / session / permission_request / task / reset —— 最后
    那个是"你落下的那段补不回来了，重新拉全量"，不是业务事件。
    """

    seq: int
    type: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PendingConfirmation:
    """一个在等口头放行的任务。"""

    task_id: str
    count: int
    instruction: str
    pending_action: str
    spoken: str


@dataclass(frozen=True, slots=True)
class PendingDecision:
    """一个在等用户拍板的任务：口头放行、批计划、还是选一个选项。

    三种停顿在网关侧统一成这一个类型 —— 按键表要不要临时把 1234 变成
    选项，只看这里的 ``kind``，不用先分别问三个接口再自己拼状态。

    没有 ``dropped`` 字段：Task 6 把"超过 4 个选项被丢弃"的数量折进了
    ``prompt`` 文本里念出来，没有作为独立字段返回，这里跟着接口的实际
    形状走，不额外造一个用不上的字段。
    """

    kind: str  # "confirm" | "plan" | "choice"
    task_id: str
    prompt: str
    options: tuple[str, ...]
    count: int


@dataclass(frozen=True, slots=True)
class SessionProgress:
    """按 3 听进度：一个 agent 会话此刻在干什么（2026-10-01 第九轮）。

    ``state``：idle / queued / running / waiting / unheard（做完了汇报还没念）。
    老 task-server 没有这个接口时网关退回全局的 ``/status``，``state`` 是空串。
    """

    spoken: str
    state: str = ""
    task_id: str | None = None
    status: str | None = None
    waiting_kind: str | None = None
    others_waiting: int = 0

    @classmethod
    def of(cls, data: dict) -> SessionProgress:
        return cls(
            spoken=data.get("spoken") or "",
            state=data.get("state") or "",
            task_id=data.get("task_id"),
            status=data.get("status"),
            waiting_kind=data.get("waiting_kind"),
            others_waiting=int(data.get("others_waiting") or 0),
        )


@dataclass(frozen=True, slots=True)
class PendingAnnouncement:
    task_id: str
    status: str
    announcement: str
    instruction: str
    # 这个任务属于哪条 agent 会话。M3 起每个任务必属一个会话；播报要带着它，
    # App 收到回拨才知道该打开哪一页（M6 的 report 帧直接用这个字段）。
    agent_session_id: str | None = None
    # 已经尝试回拨过几次。超过上限就不再打，改在用户主动打进来时告知。
    attempts: int = 0
    # 响铃时用户按了「稍后」：不再为它响铃（2026-12-29）。老 task-server 不报，当没有。
    declined: bool = False
    # 派这个活时用户的语言（2026-11-28）。老 task-server 不报，当 zh。Bark 通知（没有
    # 连接可看）按它说话；连着的 App 按那条连接的语言念结束语和按键提示。
    lang: str = "zh"


class TaskClient:
    def __init__(self, base_url: str, *, timeout: float = 30.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)
        # 这条连接的语言（2026-11-28）。``en`` 时每个请求带 ``X-Speech-Lang: en``，
        # task-server 的回话 / 进度 / 报错说英文；中文什么都不加，请求和以前逐字节一样。
        self.lang = LANG_ZH

    def _lang_kwargs(self, kwargs: dict) -> dict:
        if not is_en(self.lang):
            return kwargs
        headers = dict(kwargs.get("headers") or {})
        headers[LANG_HEADER] = LANG_EN
        return {**kwargs, "headers": headers}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> TaskClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    async def _post(self, path: str, **kwargs) -> dict:
        try:
            response = await self._http.post(path, **self._lang_kwargs(kwargs))
        except httpx.HTTPError as exc:
            raise TaskServerError(f"POST {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(
                f"POST {path} 返回 {response.status_code}：{response.text[:200]}",
                status_code=response.status_code,
                body=_error_body(response),
            )
        return response.json()

    async def _get(self, path: str) -> object:
        try:
            response = await self._http.get(path, **self._lang_kwargs({}))
        except httpx.HTTPError as exc:
            raise TaskServerError(f"GET {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(
                f"GET {path} 返回 {response.status_code}：{response.text[:200]}",
                status_code=response.status_code,
                body=_error_body(response),
            )
        return response.json()

    async def _patch(self, path: str, **kwargs) -> dict:
        try:
            response = await self._http.patch(path, **self._lang_kwargs(kwargs))
        except httpx.HTTPError as exc:
            raise TaskServerError(f"PATCH {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(
                f"PATCH {path} 返回 {response.status_code}：{response.text[:200]}",
                status_code=response.status_code,
                body=_error_body(response),
            )
        return response.json()

    async def _put(self, path: str, **kwargs) -> dict:
        try:
            response = await self._http.put(path, **self._lang_kwargs(kwargs))
        except httpx.HTTPError as exc:
            raise TaskServerError(f"PUT {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(
                f"PUT {path} 返回 {response.status_code}：{response.text[:200]}",
                status_code=response.status_code,
                body=_error_body(response),
            )
        return response.json()

    async def _delete(self, path: str) -> dict:
        try:
            response = await self._http.delete(path, **self._lang_kwargs({}))
        except httpx.HTTPError as exc:
            raise TaskServerError(f"DELETE {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(
                f"DELETE {path} 返回 {response.status_code}：{response.text[:200]}",
                status_code=response.status_code,
                body=_error_body(response),
            )
        return response.json()

    async def dispatch(
        self, instruction: str, caller_id: str, agent_session_id: str | None = None
    ) -> SpokenReply:
        """派活。

        ``agent_session_id`` 不传就由服务端落到"最近活跃"的会话（没有就新建）
        —— 电话入口就是这条路，它没有选会话的 UI。App 发过 ``session_open``
        的连接会带上具体的会话。
        """
        payload: dict[str, Any] = {"instruction": instruction, "caller_id": caller_id}
        if agent_session_id:
            payload["session_id"] = agent_session_id
            # 这个会话托盘里「待发」的图片跟这句话一起走（2026-11-01）。只在指明了
            # 会话时带：电话入口不带会话，落到「最近活跃」的那个，不该顺手捎走
            # 别人在 App 上挑好、还没说话的图。老 task-server 忽略这个字段。
            payload["attach_images"] = True
        if is_en(self.lang):
            # 英文（2026-11-28）：存进任务，播报稿和给模型的总结要求跟着走。中文不带。
            payload["lang"] = LANG_EN
        return SpokenReply.of(await self._post("/tasks", json=payload))

    async def status(self) -> SpokenReply:
        return SpokenReply.of(await self._get("/status"))  # type: ignore[arg-type]

    async def session_progress(self, agent_session_id: str) -> SessionProgress:
        """一个会话的进度（``GET /sessions/{id}/progress``，2026-10-01）。"""
        return SessionProgress.of(
            await self._get(f"/sessions/{agent_session_id}/progress")  # type: ignore[arg-type]
        )

    async def approve(self, task_id: str) -> SpokenReply:
        return SpokenReply.of(await self._post(f"/tasks/{task_id}/approve"))

    async def deny(self, task_id: str) -> SpokenReply:
        return SpokenReply.of(await self._post(f"/tasks/{task_id}/deny"))

    # ── agent 会话 ──────────────────────────────────────

    async def list_agent_sessions(self, *, include_archived: bool = False) -> list[AgentSession]:
        """会话列表，最近活跃的排前面。``include_archived`` 给 App 的会话列表快照用
        （已归档页要看得到它们）；挑「最近活跃」的那条路不能带。"""
        path = "/sessions?include_archived=true" if include_archived else "/sessions"
        rows = await self._get(path)
        return [AgentSession.of(row) for row in rows]  # type: ignore[union-attr]

    async def create_agent_session(
        self,
        workdir: str | None = None,
        title: str = "",
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        project_id: str | None = None,
    ) -> AgentSession:
        """``project_id``（2026-11-28，选项目）：从 ``projects`` 列表里选的项目，task-server 自己反查路径；
        带了就不看 ``workdir``。

        ``provider``（2026-11-05）：新会话钉哪家 AI 接口；不带 = task-server 的默认那家。
        没填好 Key 的 task-server 回 422，``detail`` 是一句中文。

        ``model`` / ``effort``（2026-11-14）：选的模型和强度，不带 = 那家的默认。"""
        payload: dict[str, Any] = {"title": title}
        if project_id:
            payload["project_id"] = project_id
        elif workdir:
            payload["workdir"] = workdir
        if provider:
            payload["provider"] = provider
        if model:
            payload["model"] = model
        if effort:
            payload["effort"] = effort
        return AgentSession.of(await self._post("/sessions", json=payload))

    # ── 选项目（2026-11-28，docs/2026-11-28-选项目.md）──────────────
    # 注意：这里**只有**手机该有的三样——看列表、收藏、申请。改「允许的文件夹」和批准申请的
    # 本机接口故意不在网关里留任何入口（也没有 Mac 控制台口令），
    # test_project_access 的对账测试会盯着这一点。

    async def list_projects(self, refresh: bool = False) -> dict:
        """``GET /projects``：``{items, default_id}``。老 task-server（404）= 空列表。"""
        path = "/projects?refresh=true" if refresh else "/projects"
        try:
            data = await self._get(path)
        except TaskServerError as exc:
            if exc.status_code == 404:
                return {"items": [], "default_id": None}
            raise
        items = data.get("items") if isinstance(data, dict) else None
        return {
            "items": [i for i in (items or []) if isinstance(i, dict)],
            "default_id": data.get("default_id") if isinstance(data, dict) else None,
        }

    async def set_project_favorite(self, project_id: str, on: bool) -> dict:
        return await self._put(f"/projects/{project_id}/favorite", json={"on": bool(on)})

    async def request_project_access(
        self, project_id: str | None = None, path: str | None = None
    ) -> dict:
        """``POST /projects/access-requests``：只建申请，批不批在 Mac 上。"""
        payload: dict[str, Any] = {}
        if project_id:
            payload["project_id"] = project_id
        elif path:
            payload["path"] = path
        return await self._post("/projects/access-requests", json=payload)

    async def available_providers(self) -> dict:
        """新建会话页能选的 AI 接口（``GET /providers?available=true``，2026-11-05）。

        只有 id / 名字 / 看不看图——Key 从来不经过网关。老 task-server 没有这个接口
        （404）就当只有 Claude：回空列表，App 不显示选择器。
        """
        try:
            data = await self._get("/providers?available=true")
        except TaskServerError as exc:
            if exc.status_code == 404:
                return {"default": "claude", "providers": []}
            raise
        rows = data.get("providers") if isinstance(data, dict) else None
        providers = [
            {"id": str(r["id"]), "name": str(r.get("name") or r["id"]), "vision": bool(r.get("vision"))}
            for r in (rows or [])
            if isinstance(r, dict) and r.get("id")
        ]
        default = data.get("default") if isinstance(data, dict) else None
        return {"default": str(default or "claude"), "providers": providers}

    async def provider_models(self, provider: str) -> dict:
        """这家有哪些模型、每个有哪几档强度（``GET /providers/{id}/models``，2026-11-14）。

        老 task-server 没有这个接口（404）→ 空列表：App 只给「自定义…」。"""
        try:
            data = await self._get(f"/providers/{provider}/models")
        except TaskServerError as exc:
            if exc.status_code == 404:
                return {"provider": provider, "default_model": "", "source": "none", "effort": False, "models": []}
            raise
        if not isinstance(data, dict):
            data = {}
        models = []
        for r in data.get("models") or []:
            if not isinstance(r, dict) or not r.get("id"):
                continue
            efforts = [
                {"id": str(e["id"]), "label": str(e.get("label") or e["id"])}
                for e in r.get("efforts") or []
                if isinstance(e, dict) and e.get("id")
            ]
            row: dict[str, Any] = {
                "id": str(r["id"]),
                "name": str(r.get("name") or r["id"]),
                "efforts": efforts,
                "default_effort": r.get("default_effort") or None,
            }
            if isinstance(r.get("vision"), bool):
                row["vision"] = r["vision"]
            models.append(row)
        return {
            "provider": str(data.get("provider") or provider),
            "default_model": str(data.get("default_model") or ""),
            "source": str(data.get("source") or "builtin"),
            "effort": bool(data.get("effort")),
            "models": models,
        }

    async def set_agent_session_model(
        self, agent_session_id: str, model: str | None, effort: str | None
    ) -> AgentSession:
        """会话里换模型 / 强度（``PUT /sessions/{id}/model``，2026-11-14）。空 = 回到默认。"""
        return AgentSession.of(
            await self._put(
                f"/sessions/{agent_session_id}/model", json={"model": model or None, "effort": effort or None}
            )
        )

    async def get_agent_session(self, agent_session_id: str) -> AgentSession:
        return AgentSession.of(await self._get(f"/sessions/{agent_session_id}"))  # type: ignore[arg-type]

    async def rename_agent_session(self, agent_session_id: str, title: str) -> AgentSession:
        return AgentSession.of(
            await self._patch(f"/sessions/{agent_session_id}", json={"title": title})
        )

    async def archive_agent_session(
        self, agent_session_id: str, *, stop: bool = False
    ) -> AgentSession:
        """归档。``stop=True`` 先停掉会话里在跑 / 等批准 / 排队的活（2026-10-05）。"""
        path = f"/sessions/{agent_session_id}"
        if stop:
            path += "?stop=true"
        return AgentSession.of(await self._delete(path))

    async def unarchive_agent_session(self, agent_session_id: str) -> AgentSession:
        """取消归档（2026-10-05）。"""
        return AgentSession.of(await self._post(f"/sessions/{agent_session_id}/unarchive"))

    async def pin_agent_session(self, agent_session_id: str) -> AgentSession:
        """置顶（2026-10-05）。"""
        return AgentSession.of(await self._post(f"/sessions/{agent_session_id}/pin"))

    async def unpin_agent_session(self, agent_session_id: str) -> AgentSession:
        """取消置顶（2026-10-05）。"""
        return AgentSession.of(await self._delete(f"/sessions/{agent_session_id}/pin"))

    async def agent_session_transcript(
        self, agent_session_id: str, after: int = 0
    ) -> list[dict]:
        """按会话聚合的 transcript。断线重连时带 ``after`` 补齐漏掉的那几条。"""
        data = await self._get(f"/sessions/{agent_session_id}/transcript?after={after}")
        if not isinstance(data, dict):
            return []
        return list(data.get("events") or [])

    # ── 权限：App 按钮的路径 ────────────────────────────

    async def agent_session_diff(self, agent_session_id: str, diff_id: str) -> dict:
        """一次文件改动的完整 diff（2026-10-02）。transcript 里只有摘要，App 点
        「全屏查看」才取这个。``rows`` 每行 ``[kind, old_no, new_no, text]``。"""
        data = await self._get(f"/sessions/{agent_session_id}/diffs/{diff_id}")
        if not isinstance(data, dict):
            raise TaskServerError("task-server 返回的 diff 不是对象")
        return data

    # ── 图片（2026-11-01）：传上来挂会话上「待发」、删、取 ─────────────

    async def upload_image(
        self, agent_session_id: str, *, data: str, thumb: str, width: int, height: int
    ) -> dict:
        """``{image: {id, width, height}, pending: [...]}``。data / thumb 是 base64 JPEG。"""
        return await self._post(
            f"/sessions/{agent_session_id}/images",
            json={"data": data, "thumb": thumb, "width": width, "height": height},
        )

    async def pending_images(self, agent_session_id: str) -> list[dict]:
        data = await self._get(f"/sessions/{agent_session_id}/images")
        pending = data.get("pending") if isinstance(data, dict) else None
        return [i for i in pending if isinstance(i, dict)] if isinstance(pending, list) else []

    async def discard_image(self, agent_session_id: str, image_id: str) -> list[dict]:
        data = await self._delete(f"/sessions/{agent_session_id}/images/{image_id}")
        pending = data.get("pending") if isinstance(data, dict) else None
        return [i for i in pending if isinstance(i, dict)] if isinstance(pending, list) else []

    async def fetch_image(self, agent_session_id: str, image_id: str, variant: str) -> dict:
        """``{image_id, variant, width, height, data}``（data 是 base64）。"""
        data = await self._get(
            f"/sessions/{agent_session_id}/images/{image_id}?variant={variant}"
        )
        if not isinstance(data, dict):
            raise TaskServerError("task-server 返回的图片不是对象")
        return data

    async def cancel_agent_session(self, agent_session_id: str) -> SpokenReply:
        """打断这个会话里正在做的事（按住打断，2026-09-28）。

        没有在做的事也是 200（``task_id`` 为空）——按下和任务恰好做完撞在
        一起是常事。
        """
        return SpokenReply.of(await self._post(f"/sessions/{agent_session_id}/cancel"))

    async def pending_permissions(self) -> list[dict]:
        data = await self._get("/permissions")
        if not isinstance(data, dict):
            return []
        return list(data.get("requests") or [])

    async def decide_permission(self, request_id: str, decision: str) -> SpokenReply:
        """按 request_id 答一条权限请求：allow / deny / allow_always。

        和电话的 ``approve``/``deny`` 打的是同一个 Future，谁先答算谁的。
        """
        return SpokenReply.of(
            await self._post(f"/permissions/{request_id}", json={"decision": decision})
        )

    async def answer_permission(self, request_id: str, choice: int | str) -> SpokenReply:
        return SpokenReply.of(
            await self._post(
                f"/permissions/{request_id}/answer", json={"choice": choice}
            )
        )

    # ── 事件流 ──────────────────────────────────────────

    async def events(self, after: int = 0) -> AsyncIterator[ServerEvent]:
        """订阅 task-server 的 SSE。

        **不轮询**：权限请求阻塞着一个模型进程在等人，transcript 要逐条滚。
        这条流是故意不结束的，调用方负责在不想要的时候取消它。

        读超时必须关掉（``read=None``）——空闲时这条连接上几分钟没有一个字节
        是常态，默认那 30 秒超时会把它一次次掐断，表现为"每半分钟重连一次"。
        """
        url = f"/events?after={after}"
        timeout = httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
        try:
            async with self._http.stream("GET", url, timeout=timeout) as response:
                if response.status_code >= 400:
                    raise TaskServerError(f"GET {url} 返回 {response.status_code}")
                seq = after
                type_ = ""
                data = ""
                async for line in response.aiter_lines():
                    if line.startswith(":"):
                        continue  # keep-alive 注释
                    if line == "":
                        if type_:
                            yield ServerEvent(seq=seq, type=type_, data=_json(data))
                        type_ = ""
                        data = ""
                        continue
                    field_name, _, value = line.partition(":")
                    value = value.lstrip()
                    if field_name == "id":
                        with_int = value.strip()
                        seq = int(with_int) if with_int.isdigit() else seq
                    elif field_name == "event":
                        type_ = value
                    elif field_name == "data":
                        # 一条事件可以有多行 data，按 SSE 规范用换行拼起来
                        data = f"{data}\n{value}" if data else value
        except httpx.HTTPError as exc:
            raise TaskServerError(f"事件流断了：{exc}") from exc

    @staticmethod
    def _to_announcement(row: dict) -> PendingAnnouncement:
        return PendingAnnouncement(
            task_id=row["id"],
            status=row["status"],
            announcement=row.get("announcement") or "",
            instruction=row.get("instruction") or "",
            attempts=row.get("announce_attempts") or 0,
            declined=bool(row.get("announce_declined")),
            agent_session_id=row.get("session_id"),
            lang=normalize_lang(row.get("lang")),
        )

    async def get_task(self, task_id: str) -> PendingAnnouncement:
        return self._to_announcement(await self._get(f"/tasks/{task_id}"))  # type: ignore[arg-type]

    async def pending_announcements(self) -> list[PendingAnnouncement]:
        rows = await self._get("/announcements")
        return [self._to_announcement(row) for row in rows]  # type: ignore[union-attr]

    async def auto_enabled(self) -> bool:
        data = await self._get("/auto")
        return bool(isinstance(data, dict) and data.get("enabled"))

    async def plan_enabled(self) -> bool:
        """plan 模式此刻开着没（2026-11-28，英文口头「turn on plan mode」先看一眼再切）。"""
        data = await self._get("/plan")
        return bool(isinstance(data, dict) and data.get("enabled"))

    async def toggle_auto(self) -> SpokenReply:
        """切换自动批准。打开时服务端会把已堆积的待确认一并放行。"""
        return SpokenReply.of(await self._post("/auto", json={}))

    async def pending_confirmation(self) -> PendingConfirmation | None:
        """服务端当前是否有任务在等口头放行。

        每通电话开始时都要问一次 —— 待确认状态不能只存在于某一次通话里，
        用户完全可能挂断之后重新打进来说「可以」。
        """
        data = await self._get("/pending-confirmation")
        if not isinstance(data, dict) or not data.get("task_id"):
            return None
        return PendingConfirmation(
            task_id=data["task_id"],
            count=data.get("count", 1),
            instruction=data.get("instruction") or "",
            pending_action=data.get("pending_action") or "",
            spoken=data.get("spoken") or "",
        )

    async def pending_decision(self, task_id: str | None = None) -> PendingDecision | None:
        """服务端当前是否有任务在等任何一种拍板：口头放行、批计划、还是选选项。

        三种停顿统一到一个查询——网关不用先猜是哪种，问一次，`kind` 里
        自然带答案，`hotkeys_for` 就靠这个字段决定 1234 当前是什么意思。

        ``task_id``：电话里刚念的那一条，还在等就先报它（老 task-server 不认，照旧报最早的）。
        """
        path = f"/pending-decision?task_id={task_id}" if task_id else "/pending-decision"
        data = await self._get(path)
        if not isinstance(data, dict) or not data.get("task_id"):
            return None
        return PendingDecision(
            kind=data["kind"],
            task_id=data["task_id"],
            prompt=data.get("prompt") or "",
            options=tuple(data.get("options") or ()),
            count=data.get("count", 1),
        )

    async def toggle_plan(self) -> SpokenReply:
        """切换 plan 模式（按 4）。不传 ``enabled`` 就是切换语义，和 /auto 对称。"""
        return SpokenReply.of(await self._post("/plan", json={}))

    async def choose(self, task_id: str, index: int) -> SpokenReply:
        """选中第 ``index`` 个选项，从 1 起，和电话上按的数字一致。

        越界服务端会返回 400——但那一步在网关侧 ``dialog.py`` 里已经用
        当前挂着的 `PendingDecision.options` 长度提前拦掉了，不该按错键
        就白跑一次网络请求；这里保持"信任调用方传的是合法下标"，出错
        照样通过 `TaskServerError` 原样往上抛，不吞。
        """
        return SpokenReply(
            **await self._post(f"/tasks/{task_id}/choose", json={"index": index})
        )

    async def plan_text(self, task_id: str) -> str:
        """取完整计划正文，供按 7 时整段念出来。

        Task 6 的四个接口里没有专门开一条"读全文"的路由——`/pending-decision`
        给的 `prompt` 只是摘要，按 7 要的是数据库里那份完整计划。没有新增
        端点：`/tasks/{id}` 本来就返回整个 `TaskView`，这里补的是网关这一侧
        多取一个字段，比开新路由改动更小。

        取的是 `plan_speech` —— 服务端已经过 `to_speech()` 清洗并限过长度的
        那一份。原始 `plan_text` 是 Markdown：标题、列表符号、反引号、完整
        路径、代码块，在屏幕上没问题，念出来就是灾难。清洗只能在服务端做，
        `to_speech` 住在 task-server 里，网关是另一个进程 import 不到它。
        `plan_text` 是老服务端的兜底，不是首选。
        """
        data = await self._get(f"/tasks/{task_id}")
        if not isinstance(data, dict):
            return ""
        return data.get("plan_speech") or data.get("plan_text") or ""

    async def mark_announced(self, task_id: str, *, status: str | None = None) -> None:
        """销账。``status``：念的是哪一轮——任务已经不在这个状态了服务端就不销
        （念一条「要你批准」的途中任务被批掉、跑完了，done 的汇报不能被一并吞掉）。
        老 task-server 不认这个参数，照旧无条件销。"""
        if status:
            await self._post(f"/tasks/{task_id}/announced", params={"status": status})
        else:
            await self._post(f"/tasks/{task_id}/announced")

    async def mark_reports_seen(self, agent_session_id: str, upto_seq: int) -> list[str]:
        """App 把这个会话的 transcript 显示到了 ``upto_seq``：文字已经在屏幕上的汇报
        记成已读（2026-10-05）。返回这次新记成已读的任务 id。"""
        data = await self._post(
            f"/sessions/{agent_session_id}/reports/seen", json={"upto_seq": int(upto_seq)}
        )
        return [str(t) for t in (data.get("marked") or [])]

    async def record_announce_attempt(self, task_id: str) -> None:
        await self._post(f"/tasks/{task_id}/announce-attempted")

    async def record_announce_declined(self, task_id: str, *, status: str) -> None:
        """响铃时用户按了「稍后」：``status`` 那一条不再响（不销账）。老 task-server 没有
        这个接口，抛 :class:`TaskServerError`，由分发器记在内存里。"""
        await self._post(f"/tasks/{task_id}/announce-declined", params={"status": status})

    async def claim_announcement(
        self, task_id: str, *, owner: str, ttl: float = 90.0, preempt: bool = False
    ) -> bool:
        """认领这一条播报：本轮由本进程负责通知用户。

        双入口期有两个网关进程在轮询同一个队列，没有这一步它们会同时通知
        （手机响两次）。返回 False 表示别人正拿着，本轮跳过这一条。
        """
        payload: dict[str, Any] = {"owner": owner, "ttl": ttl}
        if preempt:
            # 抢占（持续通话里当场念）。老 task-server 不认这个键，当普通认领处理。
            payload["preempt"] = True
        data = await self._post(f"/announcements/{task_id}/claim", json=payload)
        return bool(data.get("granted"))
