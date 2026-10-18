# SPDX-License-Identifier: AGPL-3.0-only
"""Asterisk REST Interface 客户端。

voice-gateway 独占话务控制面，呼入与呼出都从这里过：

**呼入** —— 拨号计划把 ``1001`` 交给 ``Stasis(speech2agent)``，我们在 ``StasisStart``
事件里拿到主叫号码做鉴权，分配一个 AudioSocket UUID 写进通道变量，再把通道
``continue`` 回 ``speech2agent-media`` 上下文去跑 ``AudioSocket()``。

**呼出** —— 用 ``POST /ari/channels`` 直接把一路通道拨给分机 1000 并送进同一个
Stasis 应用，接通后走和呼入完全相同的媒体路径。

主叫号码只有在 ARI 事件里才拿得到（AudioSocket 协议本身只传 UUID），这也是
把控制面放在网关而不是 task-server 的原因。
"""

from __future__ import annotations

import asyncio
import json
import uuid as uuid_mod
from collections.abc import AsyncIterator
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlparse, urlunparse

import httpx
import structlog
import websockets

log = structlog.get_logger(__name__)

# 媒体上下文，与 asterisk/etc/extensions.conf.tmpl 里的 [speech2agent-media] 一致。
MEDIA_CONTEXT = "speech2agent-media"
MEDIA_EXTENSION = "s"
CHANNEL_VAR_UUID = "AS_UUID"


class AriError(Exception):
    """ARI 请求失败。"""


@dataclass(frozen=True, slots=True)
class IncomingCall:
    """一路刚进入 Stasis 的通道。"""

    channel_id: str
    caller_number: str
    caller_name: str
    # 呼出时通过 appArgs 带下来的参数，呼入为空
    app_args: tuple[str, ...]

    @property
    def is_outbound_announcement(self) -> bool:
        """是不是我们自己发起的播报电话。"""
        return bool(self.app_args) and self.app_args[0] == "announce"

    @property
    def task_id(self) -> str | None:
        if self.is_outbound_announcement and len(self.app_args) > 1:
            return self.app_args[1]
        return None


def _esc(segment: str) -> str:
    """转义 URL 路径段。

    ``safe=""`` 不能省：通道标识可能含 ``/``（如 ``PJSIP/1000-00000001``），
    默认的 ``quote`` 会把它当路径分隔符放行，请求就打到别的端点上去了。
    """
    return quote(segment, safe="")


def _ws_url(base_url: str, path: str, params: dict[str, str]) -> str:
    parsed = urlparse(base_url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse(
        (scheme, parsed.netloc, parsed.path.rstrip("/") + path, "", urlencode(params), "")
    )


class AriClient:
    """ARI 的 REST 调用与事件订阅。"""

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        app_name: str = "speech2agent",
        *,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.app_name = app_name
        self._http = httpx.AsyncClient(
            base_url=self.base_url,
            auth=(username, password),
            timeout=timeout,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> AriClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        await self.aclose()

    # ── REST ────────────────────────────────────────────

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise AriError(f"{method} {path} 请求失败：{exc}") from exc
        if response.status_code >= 400:
            raise AriError(
                f"{method} {path} 返回 {response.status_code}：{response.text[:200]}"
            )
        return response

    async def info(self) -> dict:
        """探活，同时验证 ARI 凭据。"""
        return (await self._request("GET", "/asterisk/info")).json()

    async def active_channels(self) -> list[dict]:
        """当前所有活跃通道。回拨前用它判断线路是否空闲。"""
        return (await self._request("GET", "/channels")).json()

    async def endpoint_state(self, technology: str, resource: str) -> str:
        """分机此刻的注册状态：``online`` / ``offline`` / ``unknown``。

        回拨前看一眼：软电话没注册（``offline``）时拨出去只会换回一句
        ``Allocation failed``，还白白占掉那条播报 90 秒的认领租约。
        """
        data = (
            await self._request(
                "GET", f"/endpoints/{_esc(technology)}/{_esc(resource)}"
            )
        ).json()
        return str(data.get("state") or "unknown") if isinstance(data, dict) else "unknown"

    async def set_channel_var(self, channel_id: str, name: str, value: str) -> None:
        await self._request(
            "POST",
            f"/channels/{_esc(channel_id)}/variable",
            params={"variable": name, "value": value},
        )

    async def answer(self, channel_id: str) -> None:
        await self._request("POST", f"/channels/{_esc(channel_id)}/answer")

    async def hangup(self, channel_id: str) -> None:
        """挂断。通道可能已经自己走了，404 视为正常。"""
        try:
            await self._request("DELETE", f"/channels/{_esc(channel_id)}")
        except AriError as exc:
            if "404" not in str(exc):
                raise

    async def continue_in_dialplan(
        self,
        channel_id: str,
        *,
        context: str = MEDIA_CONTEXT,
        extension: str = MEDIA_EXTENSION,
        priority: int = 1,
    ) -> None:
        """把通道交还给拨号计划，由它去执行 AudioSocket()。"""
        await self._request(
            "POST",
            f"/channels/{_esc(channel_id)}/continue",
            params={"context": context, "extension": extension, "priority": priority},
        )

    async def hand_off_to_audiosocket(self, channel_id: str) -> str:
        """分配 UUID、写入通道变量、再把通道推回拨号计划。返回该 UUID。

        这个 UUID 就是 AudioSocket 握手时送来的标识，网关靠它把 TCP 连接
        和这一路通道对应起来。
        """
        call_uuid = str(uuid_mod.uuid4())
        await self.set_channel_var(channel_id, CHANNEL_VAR_UUID, call_uuid)
        await self.continue_in_dialplan(channel_id)
        log.info("通道交给 AudioSocket", channel=channel_id, uuid=call_uuid)
        return call_uuid

    async def originate(
        self,
        endpoint: str,
        *,
        app_args: tuple[str, ...] = (),
        caller_id: str | None = None,
        timeout_seconds: int = 45,
        variables: dict[str, str] | None = None,
    ) -> str:
        """发起呼出，接通后送进本应用的 Stasis。返回通道 id。"""
        payload: dict[str, object] = {
            "endpoint": endpoint,
            "app": self.app_name,
            "appArgs": ",".join(app_args),
            "timeout": timeout_seconds,
        }
        if caller_id:
            payload["callerId"] = caller_id
        body = {"variables": variables} if variables else None

        response = await self._request("POST", "/channels", params=payload, json=body)
        channel_id = response.json()["id"]
        log.info("已发起呼出", endpoint=endpoint, channel=channel_id, args=app_args)
        return channel_id

    # ── 事件 ────────────────────────────────────────────

    async def events(self) -> AsyncIterator[dict]:
        """订阅本应用的 ARI 事件流，断线自动重连。"""
        url = _ws_url(
            self.base_url,
            "/events",
            {
                "api_key": f"{self.username}:{self.password}",
                "app": self.app_name,
                "subscribeAll": "true",
            },
        )
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(url, ping_interval=20) as ws:
                    log.info("ARI 事件流已连接", app=self.app_name)
                    backoff = 1.0
                    async for raw in ws:
                        try:
                            yield json.loads(raw)
                        except json.JSONDecodeError:
                            log.warning("ARI 推来非 JSON 事件", raw=str(raw)[:200])
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 网络抖动、Asterisk 重启等
                log.warning("ARI 事件流断开，准备重连", error=str(exc), retry_in=backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)


def parse_dtmf(event: dict) -> tuple[str, str] | None:
    """从 ChannelDtmfReceived 事件里取出 (通道 id, 按键)。

    按键只能走 ARI：Asterisk 的 ``AudioSocket()`` 只转发音频（文档原文
    "Only audio frames will be transmitted"，模块里也确实没有 DTMF 符号）。
    而通道 ``continue`` 回拨号计划后就离开了 Stasis —— 之所以仍然收得到它的
    事件，是因为事件流是带 ``subscribeAll=true`` 连的，应用订阅的是
    ``__AST_CHANNEL_ALL_TOPIC``，覆盖所有通道而不只是 Stasis 里的那些。
    """
    if event.get("type") != "ChannelDtmfReceived":
        return None
    digit = event.get("digit")
    channel_id = (event.get("channel") or {}).get("id")
    if not digit or not channel_id:
        return None
    return channel_id, str(digit)


def parse_stasis_start(event: dict) -> IncomingCall | None:
    """把 StasisStart 事件解析成 IncomingCall，不是该事件则返回 None。"""
    if event.get("type") != "StasisStart":
        return None
    channel = event.get("channel") or {}
    caller = channel.get("caller") or {}
    return IncomingCall(
        channel_id=channel.get("id", ""),
        caller_number=caller.get("number") or "",
        caller_name=caller.get("name") or "",
        app_args=tuple(event.get("args") or ()),
    )
