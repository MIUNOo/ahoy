# SPDX-License-Identifier: AGPL-3.0-only
"""手机「申请访问」一个白名单之外的项目（2026-11-28，docs/2026-11-28-选项目.md）。

流程：手机 → 网关 → ``POST /projects/access-requests``（建一条待处理）→ 事件总线推
``access_request`` → Mac 控制台弹「iPhone 想在 ~/code/foo 工作 [拒绝] [允许一次] [加入名单]」→
Mac 上点了，经**本机**接口 ``POST /projects/access-requests/{id}/resolve`` 落定 → 事件总线推
``project_access`` → 网关转给发起申请的那台手机。

**只有 Mac 上的点击算数**：手机这一侧只能「建」和「看结果」，没有任何路径能让它自己批准。
这个类本身不管谁在调用——本机限定由 api.py 的 ``require_console`` 守着。

防骚扰：同一路径只留一条待处理（重复申请拿回同一条）；待处理上限 3；被拒绝后同一路径冷却
2 分钟；全局每分钟最多 10 次新申请；5 分钟没人理自动过期。
"""

from __future__ import annotations

import itertools
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

from .allowlist import ONCE_TTL_SECONDS, AllowList, abbreviate, check_addable
from .events import EVENT_ACCESS_REQUEST, EVENT_PROJECT_ACCESS, EventBus
from .i18n import t

log = structlog.get_logger(__name__)

STATE_PENDING = "pending"
STATE_ALLOWED_ONCE = "allowed_once"
STATE_ADDED = "added"
STATE_DENIED = "denied"
STATE_EXPIRED = "expired"

DECISION_DENY = "deny"
DECISION_ALLOW_ONCE = "allow_once"
DECISION_ADD = "add_to_list"
DECISIONS = (DECISION_DENY, DECISION_ALLOW_ONCE, DECISION_ADD)

REQUEST_TTL_SECONDS = 5 * 60
MAX_PENDING = 3
DENY_COOLDOWN_SECONDS = 2 * 60
RATE_WINDOW_SECONDS = 60.0
RATE_MAX = 10


class AccessRequestError(Exception):
    """申请被拒在门外。``code`` ∈ too_many / cooldown / rate；``http`` 是该回的状态码。"""

    def __init__(self, code: str, message: str, http: int = 429) -> None:
        super().__init__(message)
        self.code = code
        self.http = http


class RequestNotFound(Exception):
    pass


@dataclass(slots=True)
class AccessRequest:
    id: str
    path: Path  # 真实路径，只在服务端和本机接口里出现
    project_id: str
    created_at: float
    expires_at: float
    lang: str = "zh"
    state: str = STATE_PENDING
    resolved_at: float | None = None

    @property
    def name(self) -> str:
        return self.path.name or str(self.path)

    def local_view(self) -> dict:
        """Mac 控制台看的（路径只缩写成 ``~/…``，够认；带真实路径的是 ``full_path``）。"""
        return {
            "id": self.id,
            "state": self.state,
            "name": self.name,
            "path": abbreviate(self.path),
            "full_path": str(self.path),
            "project_id": self.project_id,
            "requested_at": int(self.created_at),
            "expires_at": int(self.expires_at),
        }


class AccessRequests:
    def __init__(
        self,
        allowlist: AllowList,
        bus: EventBus,
        *,
        clock: Callable[[], float] = time.time,
        ttl: float = REQUEST_TTL_SECONDS,
        max_pending: int = MAX_PENDING,
        cooldown: float = DENY_COOLDOWN_SECONDS,
        rate_max: int = RATE_MAX,
    ) -> None:
        self._allow = allowlist
        self._bus = bus
        self._clock = clock
        self._ttl = ttl
        self._max_pending = max_pending
        self._cooldown = cooldown
        self._rate_max = rate_max
        self._by_id: dict[str, AccessRequest] = {}
        self._denied_until: dict[str, float] = {}
        self._recent: deque[float] = deque()
        self._counter = itertools.count(1)

    # ── 手机侧 ─────────────────────────────────────────

    def create(self, path: Path, project_id: str, lang: str = "zh") -> AccessRequest:
        """建一条待处理申请（或拿回同一路径已有的那条）。限流不通过就抛 AccessRequestError。"""
        self.sweep()
        key = str(path)
        for req in self._by_id.values():
            if req.state == STATE_PENDING and str(req.path) == key:
                return req  # 同一路径去重：不重复打扰 Mac
        now = self._clock()
        if self._denied_until.get(key, 0) > now:
            raise AccessRequestError(
                "access_cooldown", t("access_cooldown", lang, name=path.name or key)
            )
        if sum(1 for r in self._by_id.values() if r.state == STATE_PENDING) >= self._max_pending:
            raise AccessRequestError("access_too_many", t("access_too_many", lang))
        while self._recent and now - self._recent[0] > RATE_WINDOW_SECONDS:
            self._recent.popleft()
        if len(self._recent) >= self._rate_max:
            raise AccessRequestError("access_rate", t("access_rate", lang))
        self._recent.append(now)
        req = AccessRequest(
            id=f"ar_{next(self._counter)}_{int(now * 1000) % 100000:05d}",
            path=path,
            project_id=project_id,
            created_at=now,
            expires_at=now + self._ttl,
            lang=lang,
        )
        self._by_id[req.id] = req
        log.info("访问申请：新建", id=req.id, path=str(path))
        self._bus.publish(EVENT_ACCESS_REQUEST, req.local_view())
        return req

    def get(self, request_id: str) -> AccessRequest | None:
        self.sweep()
        return self._by_id.get(request_id)

    # ── Mac 侧 ─────────────────────────────────────────

    def pending(self) -> list[AccessRequest]:
        self.sweep()
        return [r for r in self._by_id.values() if r.state == STATE_PENDING]

    def resolve(self, request_id: str, decision: str) -> AccessRequest:
        """Mac 上点了按钮。已经落定的再点是幂等的（返回现状，不重复生效）。"""
        self.sweep()
        req = self._by_id.get(request_id)
        if req is None:
            raise RequestNotFound(request_id)
        if req.state != STATE_PENDING:
            return req
        now = self._clock()
        if decision == DECISION_DENY:
            req.state = STATE_DENIED
            self._denied_until[str(req.path)] = now + self._cooldown
        elif decision == DECISION_ALLOW_ONCE:
            self._allow.grant_once(req.path, ONCE_TTL_SECONDS)
            req.state = STATE_ALLOWED_ONCE
        elif decision == DECISION_ADD:
            # 走和手动添加同一套检查（以防申请之后那个目录变成了符号链接之类）。
            resolved, warnings = check_addable(req.path)
            self._allow.add(resolved, confirm_broad=True)  # Mac 上点的就是确认
            req.state = STATE_ADDED
        else:
            raise ValueError(decision)
        req.resolved_at = now
        log.info("访问申请：已处理", id=req.id, decision=decision)
        self._publish_resolved(req)
        return req

    def sweep(self) -> list[AccessRequest]:
        """把过期的标成 expired 并推事件。返回这次新过期的。"""
        now = self._clock()
        out: list[AccessRequest] = []
        for req in self._by_id.values():
            if req.state == STATE_PENDING and req.expires_at <= now:
                req.state = STATE_EXPIRED
                req.resolved_at = now
                out.append(req)
        for req in out:
            log.info("访问申请：过期", id=req.id)
            self._publish_resolved(req)
        # 老的已落定记录不用留：只留最近 5 分钟内落定的，够补发状态。
        for rid in [
            r.id
            for r in self._by_id.values()
            if r.state != STATE_PENDING and r.resolved_at is not None and now - r.resolved_at > 300
        ]:
            del self._by_id[rid]
        return out

    def message_for(self, req: AccessRequest) -> str:
        key = {
            STATE_PENDING: "access_pending",
            STATE_ALLOWED_ONCE: "access_allowed_once",
            STATE_ADDED: "access_added",
            STATE_DENIED: "access_denied",
            STATE_EXPIRED: "access_expired",
        }[req.state]
        return t(key, req.lang, name=req.name)

    def phone_view(self, req: AccessRequest) -> dict:
        """发给手机的：没有真实路径，只有 id、状态、一句话。"""
        return {
            "request_id": req.id,
            "id": req.project_id,
            "state": req.state,
            "message": self.message_for(req),
        }

    def _publish_resolved(self, req: AccessRequest) -> None:
        self._bus.publish(EVENT_PROJECT_ACCESS, self.phone_view(req))
