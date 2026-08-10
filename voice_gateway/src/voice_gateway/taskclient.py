"""task-server 的 HTTP 客户端。

网关跑在 WSL，task-server 跑在 Windows 宿主机（``claude`` CLI 在那边）。
mirrored 网络模式下两者用 127.0.0.1 就能互通。
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import structlog

log = structlog.get_logger(__name__)


class TaskServerError(Exception):
    pass


@dataclass(frozen=True, slots=True)
class SpokenReply:
    spoken: str
    task_id: str | None = None
    status: str | None = None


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
class PendingAnnouncement:
    task_id: str
    status: str
    announcement: str
    instruction: str
    # 已经尝试回拨过几次。超过上限就不再打，改在用户主动打进来时告知。
    attempts: int = 0


class TaskClient:
    def __init__(self, base_url: str, *, timeout: float = 30.0) -> None:
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> TaskClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    async def _post(self, path: str, **kwargs) -> dict:
        try:
            response = await self._http.post(path, **kwargs)
        except httpx.HTTPError as exc:
            raise TaskServerError(f"POST {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(f"POST {path} 返回 {response.status_code}：{response.text[:200]}")
        return response.json()

    async def _get(self, path: str) -> object:
        try:
            response = await self._http.get(path)
        except httpx.HTTPError as exc:
            raise TaskServerError(f"GET {path} 失败：{exc}") from exc
        if response.status_code >= 400:
            raise TaskServerError(f"GET {path} 返回 {response.status_code}：{response.text[:200]}")
        return response.json()

    async def dispatch(self, instruction: str, caller_id: str) -> SpokenReply:
        data = await self._post(
            "/tasks", json={"instruction": instruction, "caller_id": caller_id}
        )
        return SpokenReply(**data)

    async def status(self) -> SpokenReply:
        data = await self._get("/status")
        return SpokenReply(**data)  # type: ignore[arg-type]

    async def approve(self, task_id: str) -> SpokenReply:
        return SpokenReply(**await self._post(f"/tasks/{task_id}/approve"))

    async def deny(self, task_id: str) -> SpokenReply:
        return SpokenReply(**await self._post(f"/tasks/{task_id}/deny"))

    @staticmethod
    def _to_announcement(row: dict) -> PendingAnnouncement:
        return PendingAnnouncement(
            task_id=row["id"],
            status=row["status"],
            announcement=row.get("announcement") or "",
            instruction=row.get("instruction") or "",
            attempts=row.get("announce_attempts") or 0,
        )

    async def get_task(self, task_id: str) -> PendingAnnouncement:
        return self._to_announcement(await self._get(f"/tasks/{task_id}"))  # type: ignore[arg-type]

    async def pending_announcements(self) -> list[PendingAnnouncement]:
        rows = await self._get("/announcements")
        return [self._to_announcement(row) for row in rows]  # type: ignore[union-attr]

    async def auto_enabled(self) -> bool:
        data = await self._get("/auto")
        return bool(isinstance(data, dict) and data.get("enabled"))

    async def toggle_auto(self) -> SpokenReply:
        """切换自动批准。打开时服务端会把已堆积的待确认一并放行。"""
        return SpokenReply(**await self._post("/auto", json={}))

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

    async def pending_decision(self) -> PendingDecision | None:
        """服务端当前是否有任务在等任何一种拍板：口头放行、批计划、还是选选项。

        三种停顿统一到一个查询——网关不用先猜是哪种，问一次，`kind` 里
        自然带答案，`hotkeys_for` 就靠这个字段决定 1234 当前是什么意思。
        """
        data = await self._get("/pending-decision")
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
        return SpokenReply(**await self._post("/plan", json={}))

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

    async def mark_announced(self, task_id: str) -> None:
        await self._post(f"/tasks/{task_id}/announced")

    async def record_announce_attempt(self, task_id: str) -> None:
        await self._post(f"/tasks/{task_id}/announce-attempted")
