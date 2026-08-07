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

    async def mark_announced(self, task_id: str) -> None:
        await self._post(f"/tasks/{task_id}/announced")

    async def record_announce_attempt(self, task_id: str) -> None:
        await self._post(f"/tasks/{task_id}/announce-attempted")
