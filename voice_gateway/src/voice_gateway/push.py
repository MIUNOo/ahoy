# SPDX-License-Identifier: AGPL-3.0-only
"""真推送（2026-12-05，见 docs/2026-12-05-真推送设计.md §2）：经无状态中继叫醒手机。

手机在中继那里用自己的 APNs / PushKit 令牌换一对 ``handle`` + ``secret``（中继把令牌
封进 handle，自己什么都不存），再经 WS 的 ``push_register`` 交给这台 Mac。Mac 要叫人时，
拿 secret 给一次 ``POST /v1/push`` 签名，中继拆开 handle、按固定模板发 APNs。

这个模块四样东西：

- :class:`PushStore`：每台设备（``hello.device_id``）一条记录，存 handle 和 secret。
  文件 0600、原子写；``auth`` 指纹对不上当前 ``WS_AUTH_TOKEN`` 的记录忽略并清掉（换 token
  就等于「所有手机解除配对」），``last_seen`` 超过 ``PUSH_DEVICE_TTL_DAYS`` 的也清掉。
- :class:`RelayClient`：签名、发请求、把中继的错误码翻成 :class:`PushResult`；``clock_skew``
  带着服务器时间重试一次；每个中继主机一个熔断器（连续 3 次网络错误 / 5xx → 60 秒不碰）。
- :func:`ring_plan`：纯函数，这一轮哪些连接走 WS、哪些设备走推送响铃、哪些只发通知。
- :class:`PushRinger`：上面三样拼起来给 :mod:`~voice_gateway.notifier` 用。

**推给中继的请求里没有任何内容**：只有 handle、``kind`` / ``reason`` 两个枚举、
``data {t: task_id, r: ring_id, g: 配对指纹}`` 三个不透明 id。任务标题、汇报稿、会话名
一个字都不进去——标题等手机连上来之后经 WS ``report`` 帧拿。

**日志**：只记设备 id 的前 8 位、kind、reason、中继的 HTTP 状态和错误码、耗时、task、
ring_id。handle、secret、``g``、中继的响应体一律不记。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import structlog

from .fsperm import restrict_to_user

log = structlog.get_logger(__name__)

# ── 协议常量（§1.1 / §1.2 / §1.4）─────────────────────────

SIGN_DOMAIN = "s2a-push-v1"
G_DOMAIN = b"s2a-ring-g"
AUTH_SCHEME = "S2A1"
PUSH_PATH = "/v1/push"
INFO_PATH = "/v1/info"

KIND_VOIP = "voip"
KIND_ALERT = "alert"
HANDLE_KINDS = (KIND_VOIP, KIND_ALERT)

MODE_RING = "ring"
MODE_NOTIFY = "notify"
MODE_OFF = "off"
MODES = (MODE_RING, MODE_NOTIFY, MODE_OFF)

ENVS = ("sandbox", "production")

# push 请求体里的 kind / reason。
PUSH_RING = "ring"
PUSH_NOTICE = "notice"
REASON_RING = "ring"
REASON_DONE = "done"
REASON_WAITING = "waiting"
REASON_MISSED = "missed"
REASON_TEST = "test"

STATUS_ACTIVE = "active"
STATUS_INVALID = "invalid"

# push_state 帧的 status（§1.3）。
STATE_ACTIVE = "active"
STATE_REREGISTER = "reregister"
STATE_DISABLED = "disabled"
STATE_RELAY_REFUSED = "relay_refused"

# 每轮 WS 响铃之后等多久没收到 ``ringing`` 就改用推送（§2.3）。DERP / iroh 往返实测
# 330ms–1.4s，6 秒够来回几趟。
RING_ACK_TIMEOUT = 6.0

# 熔断：连续这么多次网络错误 / 5xx，这个中继主机就这么多秒不碰。
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN = 60.0

# 「未接」通知没发出去时隔多久再试（2026-12-29）。国内连中继常常 ConnectTimeout，以前试一次就算了，
# 用户什么都收不到。第四次重试落在熔断的 60 秒之后；一共试约 20 分钟，再久就没意义了。
MISSED_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0, 30.0, 70.0, 180.0, 300.0, 600.0)

# 校验（§2.5）。
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")
_HANDLE_RE = re.compile(r"^[A-Za-z0-9._-]{1,512}$")
# 中继发的 secret 是 b64url、不带 '=' 填充（relay/testvectors/v1.json 的 encodings）。
_SECRET_RE = re.compile(r"^[A-Za-z0-9_-]{22,64}$")
_COLLAPSE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
MAX_STALE_FINGERPRINTS = 16
MAX_RELAY_URL = 256
MAX_APP_VERSION = 32

# last_seen 至少隔这么久才落一次盘：每次连上都写一遍文件没有意义，TTL 按天算。
TOUCH_WRITE_INTERVAL = 3600.0


def device_short(device_id: str | None) -> str | None:
    """日志里的设备 id：只留前 8 位。"""
    return device_id[:8] if device_id else None


def valid_device_id(raw: object) -> str | None:
    if isinstance(raw, str) and DEVICE_ID_RE.match(raw):
        return raw
    return None


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def auth_fingerprint(ws_auth_token: str) -> str:
    """``sha256(WS_AUTH_TOKEN)`` 的前 16 个十六进制字符。换 token = 所有记录作废。"""
    return hashlib.sha256(ws_auth_token.encode("utf-8")).hexdigest()[:16]


def make_ring_id(task_id: str) -> str:
    return f"{task_id}.{secrets.token_hex(3)}"


def pairing_fingerprint(secret: str) -> str:
    """``g = b64url(HMAC-SHA256(secret_bytes, "s2a-ring-g"))[:11]``（§1.4）。"""
    return b64url(hmac.new(b64url_decode(secret), G_DOMAIN, hashlib.sha256).digest())[:11]


def signature(secret: str, ts: int | str, nonce: str, body: bytes) -> str:
    """``sig = HMAC-SHA256(b64url_decode(secret), "s2a-push-v1\\n" + ts + "\\n" + nonce + "\\n"
    + hex(sha256(body)))``（§1.1），b64url 不带填充。"""
    message = f"{SIGN_DOMAIN}\n{ts}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
    return b64url(hmac.new(b64url_decode(secret), message, hashlib.sha256).digest())


def authorization(ts: int | str, nonce: str, sig: str) -> str:
    return f"{AUTH_SCHEME} ts={ts}, nonce={nonce}, sig={sig}"


def encode_body(body: dict) -> bytes:
    """请求体的确切字节。签名盖的就是这些字节，所以只编一次、原样发出去。"""
    return json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def collapse_for(task_id: str) -> str | None:
    """task_id → ``apns-collapse-id``。不合规的（太长、有怪字符）用它的哈希。"""
    if _COLLAPSE_RE.match(task_id):
        return task_id
    return "t" + hashlib.sha256(task_id.encode()).hexdigest()[:32] if task_id else None


def notice_reason(status: str) -> str:
    """任务状态 → 通知的 reason 枚举。只有枚举，不带任何文字。"""
    return REASON_WAITING if status.startswith("needs_") else REASON_DONE


# ── 中继地址 ───────────────────────────────────────────────


def _is_loopback_host(host: str) -> bool:
    if host in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_relay_url(
    raw: object, *, allowed_hosts: Iterable[str] = (), allow_insecure: bool = False
) -> tuple[str | None, str | None]:
    """校验手机报上来的中继地址。返回 ``(规范化后的地址, None)`` 或 ``(None, 原因)``。

    原因是给 ``push_state.reason`` 的代码：``bad_url`` / ``not_https`` / ``host_not_allowed``。
    https 必须；http 只在 ``PUSH_ALLOW_INSECURE_RELAY=true`` 且是回环地址时放行（测试用）。
    ``PUSH_RELAY_ALLOWED_HOSTS`` 非空时主机名必须在里面（``host`` 或 ``host:port`` 都认）。
    """
    if not isinstance(raw, str) or not raw.strip() or len(raw) > MAX_RELAY_URL:
        return None, "bad_url"
    try:
        parts = urlsplit(raw.strip())
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return None, "bad_url"
    if not host or parts.query or parts.fragment or parts.username or parts.password:
        return None, "bad_url"
    scheme = parts.scheme.lower()
    if scheme == "http":
        if not (allow_insecure and _is_loopback_host(host)):
            return None, "not_https"
    elif scheme != "https":
        return None, "not_https"
    allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if allowed:
        netloc = f"{host}:{port}" if port else host
        if host not in allowed and netloc not in allowed:
            return None, "host_not_allowed"
    return raw.strip().rstrip("/"), None


def relay_host(relay: str) -> str:
    try:
        parts = urlsplit(relay)
        return parts.netloc.lower() or relay
    except ValueError:
        return relay


# ── 设备记录 ───────────────────────────────────────────────


@dataclass(slots=True)
class DeviceRecord:
    """一台设备的推送登记（§2.1）。handle / secret 是凭据，不进日志、不进 status 帧。"""

    relay: str
    env: str
    mode: str
    alert_ok: bool
    handles: dict[str, dict[str, str]]
    auth: str
    registered_at: float
    last_seen: float
    platform: str | None = None
    lang: str | None = None
    app: str | None = None
    status: str = STATUS_ACTIVE
    retry_after: float | None = None

    def to_json(self) -> dict:
        data = {
            "relay": self.relay,
            "env": self.env,
            "mode": self.mode,
            "alert_ok": self.alert_ok,
            "platform": self.platform,
            "lang": self.lang,
            "app": self.app,
            "handles": self.handles,
            "auth": self.auth,
            "registered_at": self.registered_at,
            "last_seen": self.last_seen,
            "status": self.status,
        }
        if self.retry_after is not None:
            data["retry_after"] = self.retry_after
        return data

    @classmethod
    def from_json(cls, data: Any) -> DeviceRecord | None:
        if not isinstance(data, dict):
            return None
        try:
            handles: dict[str, dict[str, str]] = {}
            for kind, value in (data.get("handles") or {}).items():
                if (
                    kind in HANDLE_KINDS
                    and isinstance(value, dict)
                    and isinstance(value.get("handle"), str)
                    and isinstance(value.get("secret"), str)
                ):
                    handles[kind] = {"handle": value["handle"], "secret": value["secret"]}
            retry_after = data.get("retry_after")
            return cls(
                relay=str(data["relay"]),
                env=str(data.get("env") or "production"),
                mode=str(data.get("mode") or MODE_RING),
                alert_ok=bool(data.get("alert_ok")),
                handles=handles,
                auth=str(data.get("auth") or ""),
                registered_at=float(data.get("registered_at") or 0),
                last_seen=float(data.get("last_seen") or 0),
                platform=data.get("platform") if isinstance(data.get("platform"), str) else None,
                lang=data.get("lang") if isinstance(data.get("lang"), str) else None,
                app=data.get("app") if isinstance(data.get("app"), str) else None,
                status=STATUS_INVALID if data.get("status") == STATUS_INVALID else STATUS_ACTIVE,
                retry_after=float(retry_after) if isinstance(retry_after, (int, float)) else None,
            )
        except (KeyError, TypeError, ValueError):
            return None

    @property
    def kinds(self) -> list[str]:
        return [k for k in HANDLE_KINDS if k in self.handles]

    def ring_handle_kind(self) -> str | None:
        """响铃用哪个 handle：有 voip 用 voip；没有就用 alert（要通知权限）。"""
        if KIND_VOIP in self.handles:
            return KIND_VOIP
        if KIND_ALERT in self.handles and self.alert_ok:
            return KIND_ALERT
        return None

    def notice_handle_kind(self) -> str | None:
        return KIND_ALERT if KIND_ALERT in self.handles and self.alert_ok else None

    def rate_limited(self, now: float) -> bool:
        return self.retry_after is not None and now < self.retry_after

    def can_ring(self, now: float) -> bool:
        return (
            self.mode == MODE_RING
            and self.ring_handle_kind() is not None
            and not self.rate_limited(now)
        )

    def can_notice(self, now: float) -> bool:
        return self.notice_handle_kind() is not None and not self.rate_limited(now)

    def pushable(self, now: float) -> bool:
        """这条记录这一刻能不能把人叫醒（响铃或通知）。"""
        if self.mode == MODE_RING:
            return self.can_ring(now)
        if self.mode == MODE_NOTIFY:
            return self.can_notice(now)
        return False


class PushStore:
    """``devices.json``：``{"v": 1, "devices": {device_id: record}}``。

    启动时读一次，变了就写（0600，tmp + ``os.replace``）。文件不存在时什么都不建——
    没有手机登记过推送的安装，磁盘上一个新文件都不会多。
    """

    def __init__(
        self,
        path: Path | None,
        *,
        auth: str,
        ttl_days: float = 30,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = path
        self._auth = auth
        self._ttl = max(0.0, float(ttl_days)) * 86400
        self._clock = clock
        self._records: dict[str, DeviceRecord] = {}
        self._last_write: dict[str, float] = {}
        self.load()

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def auth(self) -> str:
        return self._auth

    def load(self) -> None:
        self._records = {}
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("推送设备表读不回来，当空表", error=type(exc).__name__)
            return
        devices = raw.get("devices") if isinstance(raw, dict) else None
        if not isinstance(devices, dict):
            return
        for device_id, data in devices.items():
            if not valid_device_id(device_id):
                continue
            record = DeviceRecord.from_json(data)
            if record is not None:
                self._records[device_id] = record
        if self._prune():
            self.save()

    def _prune(self) -> bool:
        """清掉 auth 对不上的和太久没见的。返回清没清。"""
        now = self._clock()
        gone = [
            device_id
            for device_id, record in self._records.items()
            if record.auth != self._auth or (self._ttl and now - record.last_seen > self._ttl)
        ]
        for device_id in gone:
            self._records.pop(device_id, None)
        if gone:
            log.info("推送设备表清掉过期 / 配对作废的记录", 条数=len(gone))
        return bool(gone)

    def save(self) -> None:
        if self._path is None:
            return
        payload = json.dumps(
            {"v": 1, "devices": {k: v.to_json() for k, v in self._records.items()}},
            ensure_ascii=False,
            sort_keys=True,
        )
        tmp = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            restrict_to_user(self._path.parent, directory=True)
            # 先以 0600 建好 tmp 再写：文件从出现的第一刻起就只有自己能读。
            # （Windows 没有 fchmod，权限位也不管别的用户：那里按路径改访问控制表，见 fsperm。）
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                else:
                    restrict_to_user(tmp)
                os.write(fd, payload.encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self._path)
        except OSError as exc:
            log.warning("推送设备表写盘失败", error=type(exc).__name__)
            with contextlib.suppress(OSError):
                tmp.unlink()

    # ── 读 ──

    def get(self, device_id: str | None) -> DeviceRecord | None:
        if not device_id:
            return None
        record = self._records.get(device_id)
        if record is None or record.auth != self._auth:
            return None
        return record

    def active_devices(self) -> dict[str, DeviceRecord]:
        """auth 对得上、没过期的所有记录（不管 mode）。"""
        now = self._clock()
        return {
            device_id: record
            for device_id, record in self._records.items()
            if record.auth == self._auth and not (self._ttl and now - record.last_seen > self._ttl)
        }

    def relays(self) -> list[str]:
        return sorted({record.relay for record in self.active_devices().values()})

    # ── 写 ──

    def upsert(self, device_id: str, record: DeviceRecord) -> None:
        self._records[device_id] = record
        self._last_write[device_id] = self._clock()
        self.save()

    def remove(self, device_id: str) -> bool:
        if self._records.pop(device_id, None) is None:
            return False
        self._last_write.pop(device_id, None)
        self.save()
        return True

    def touch(self, device_id: str | None) -> DeviceRecord | None:
        """这台设备又连上来了：更新 last_seen（隔一小时以上才落盘）。"""
        record = self.get(device_id)
        if record is None or device_id is None:
            return None
        now = self._clock()
        record.last_seen = now
        if now - self._last_write.get(device_id, 0.0) >= TOUCH_WRITE_INTERVAL:
            self._last_write[device_id] = now
            self.save()
        return record

    def drop_handle(self, device_id: str, kind: str) -> None:
        """中继说这个 handle 不能用了（410 / 401）：删掉这一类，记成要重新登记。"""
        record = self._records.get(device_id)
        if record is None:
            return
        record.handles.pop(kind, None)
        record.status = STATUS_INVALID
        self.save()

    def set_retry_after(self, device_id: str, until: float) -> None:
        record = self._records.get(device_id)
        if record is None:
            return
        record.retry_after = until
        self.save()


# ── 中继客户端 ─────────────────────────────────────────────


@dataclass(slots=True)
class PushResult:
    ok: bool
    status: int | None = None  # HTTP 状态；网络错误 / 熔断时 None
    code: str | None = None  # 中继的错误码，或本地的 network / circuit_open / bad_response
    retry_after: float | None = None
    apns_id: str | None = None
    # clock_skew 时中继报的服务器时间（有它才能校正后重试）。
    server_time: float | None = None

    @property
    def invalidates_handle(self) -> bool:
        """这个 handle 再也用不了了（§1.1 表：401 签名 / 失效 / 过期，410 一族）。"""
        if self.status == 410:
            return True
        return self.status == 401 and self.code in (
            "bad_signature",
            "handle_invalid",
            "handle_expired",
        )

    @property
    def is_bug(self) -> bool:
        return self.status in (400, 409, 413)

    @property
    def permanent(self) -> bool:
        """再发一遍也是同一个结果（4xx，限流和超时除外）。"""
        return self.status is not None and 400 <= self.status < 500 and self.status not in (408, 429)


@dataclass(slots=True)
class _Breaker:
    failures: int = 0
    open_until: float = 0.0
    logged: bool = False


class RelayClient:
    """``POST /v1/push`` 的签名客户端（§1.1、§2.2）。"""

    def __init__(
        self,
        *,
        timeout: float = 5.0,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        breaker_threshold: int = BREAKER_THRESHOLD,
        breaker_cooldown: float = BREAKER_COOLDOWN,
    ) -> None:
        self._timeout = timeout
        self._transport = transport
        self._clock = clock
        self._monotonic = monotonic
        self._client: httpx.AsyncClient | None = None
        self._breakers: dict[str, _Breaker] = {}
        self._offsets: dict[str, float] = {}
        self._threshold = breaker_threshold
        self._cooldown = breaker_cooldown

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout, transport=self._transport, follow_redirects=False
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def circuit_open(self, relay: str) -> bool:
        breaker = self._breakers.get(relay_host(relay))
        return breaker is not None and self._monotonic() < breaker.open_until

    def build_body(
        self,
        handle: str,
        kind: str,
        reason: str,
        data: dict[str, str | int],
        *,
        collapse: str | None = None,
        ttl: int | None = None,
    ) -> dict:
        body: dict[str, Any] = {"v": 1, "handle": handle, "kind": kind, "reason": reason}
        if collapse:
            body["collapse"] = collapse
        if ttl is not None:
            body["ttl"] = ttl
        body["data"] = data
        return body

    async def push(
        self,
        relay: str,
        handle: str,
        secret: str,
        *,
        kind: str,
        reason: str,
        data: dict[str, str | int],
        collapse: str | None = None,
        ttl: int | None = None,
    ) -> PushResult:
        host = relay_host(relay)
        if self.circuit_open(relay):
            return PushResult(ok=False, code="circuit_open")
        raw = encode_body(self.build_body(handle, kind, reason, data, collapse=collapse, ttl=ttl))
        url = relay.rstrip("/") + PUSH_PATH
        result = await self._send(url, host, raw, secret)
        if result.status == 401 and result.code == "clock_skew" and result.server_time is not None:
            # 带回来的 server_time 已经记进 _offsets；按校正后的时间重签一次。
            log.warning(
                "推送中继说本机时钟偏了，校正后重试一次",
                relay=host,
                偏差秒=round(self._offsets.get(host, 0.0), 1),
            )
            result = await self._send(url, host, raw, secret)
        self._account(host, result)
        return result

    async def _send(self, url: str, host: str, raw: bytes, secret: str) -> PushResult:
        ts = int(self._clock() + self._offsets.get(host, 0.0))
        nonce = b64url(secrets.token_bytes(16))
        try:
            sig = signature(secret, ts, nonce, raw)
        except (ValueError, TypeError):
            return PushResult(ok=False, code="bad_secret")
        headers = {
            "Content-Type": "application/json",
            "Authorization": authorization(ts, nonce, sig),
        }
        try:
            response = await self._http().post(url, content=raw, headers=headers)
        except httpx.HTTPError as exc:
            return PushResult(ok=False, code="network:" + type(exc).__name__)
        return self._parse(host, response)

    def _parse(self, host: str, response: httpx.Response) -> PushResult:
        status = response.status_code
        try:
            body = response.json()
        except ValueError:
            body = None
        if status == 200:
            apns_id = body.get("apns_id") if isinstance(body, dict) else None
            ok = isinstance(body, dict) and body.get("ok") is True
            return PushResult(
                ok=ok,
                status=status,
                code=None if ok else "bad_response",
                apns_id=apns_id if isinstance(apns_id, str) else None,
            )
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        code = code if isinstance(code, str) and len(code) <= 64 else None
        retry_after = None
        if isinstance(error, dict) and isinstance(error.get("retry_after"), (int, float)):
            retry_after = float(error["retry_after"])
        else:
            header = response.headers.get("Retry-After")
            if header:
                try:
                    retry_after = float(header)
                except ValueError:
                    retry_after = None
        if status == 401 and code == "clock_skew":
            server_time = error.get("server_time") if isinstance(error, dict) else None
            if isinstance(server_time, (int, float)) and not isinstance(server_time, bool):
                self._offsets[host] = float(server_time) - self._clock()
                return PushResult(ok=False, status=status, code=code, server_time=float(server_time))
            return PushResult(ok=False, status=status, code=code)
        return PushResult(ok=False, status=status, code=code, retry_after=retry_after)

    def _account(self, host: str, result: PushResult) -> None:
        breaker = self._breakers.setdefault(host, _Breaker())
        transient = result.status is None and (result.code or "").startswith("network")
        transient = transient or (result.status is not None and result.status >= 500)
        if not transient:
            if result.status is not None:
                breaker.failures = 0
                breaker.logged = False
            return
        breaker.failures += 1
        if breaker.failures >= self._threshold:
            breaker.open_until = self._monotonic() + self._cooldown
            breaker.failures = 0
            if not breaker.logged:
                breaker.logged = True
                log.warning(
                    "推送中继连续失败，暂停使用",
                    relay=host,
                    秒=self._cooldown,
                    status=result.status,
                    code=result.code,
                )

    async def info(self, relay: str) -> int | None:
        """``GET /v1/info``：启动时看一眼中继在不在。只返回 HTTP 状态，不看内容。"""
        try:
            response = await self._http().get(relay.rstrip("/") + INFO_PATH)
        except httpx.HTTPError:
            return None
        return response.status_code


# ── 这一轮怎么响 ───────────────────────────────────────────


@dataclass(slots=True)
class RingPlan:
    """:func:`ring_plan` 的结果。

    - ``ws_targets``：走 WS 响铃的连接（保持原来的先后顺序）。
    - ``push_ring``：没有能响的 WS 连接、走推送响铃的设备。
    - ``push_notice``：``mode=notify`` 的设备，只发一条通知。
    - ``escalate``：在 ``ws_targets`` 里、但有推送记录能响铃的设备——WS 发出去
      :data:`RING_ACK_TIMEOUT` 秒还没收到 ``ringing``，就改推送（§2.3）。
    """

    ws_targets: list = field(default_factory=list)
    push_ring: list[str] = field(default_factory=list)
    push_notice: list[str] = field(default_factory=list)
    escalate: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.ws_targets or self.push_ring or self.push_notice)

    @property
    def notice_only(self) -> bool:
        return bool(self.push_notice) and not self.ws_targets and not self.push_ring


def ws_ringable(client: Any) -> bool:
    """§2.2 规则 2：这条连接响 WS 铃靠得住吗。"""
    if not getattr(client, "can_report", False):
        return False
    if getattr(client, "in_call", False) or getattr(client, "platform", None) == "macos":
        return True
    presence = getattr(client, "presence", None)
    if presence is None:
        # 老 App（不报 presence）：照今天的规矩，能出声就响。
        return True
    return bool(presence.fg or presence.keep)


def ring_plan(
    clients: Iterable[Any],
    devices: dict[str, DeviceRecord],
    *,
    now: float | None = None,
) -> RingPlan:
    """这一轮哪些连接走 WS、哪些设备走推送（§2.2 的核心规则，纯函数）。

    ``devices`` 是有效的推送记录（auth 对得上、没过期）。没有一条推送记录时，结果就是
    「所有能出声的连接」——和今天逐字一样。
    """
    now = time.time() if now is None else now
    clients = list(clients)
    def usable(device_id: str | None) -> DeviceRecord | None:
        record = devices.get(device_id) if device_id else None
        return record if record is not None and record.pushable(now) else None

    plan = RingPlan()
    ringable_devices: set[str] = set()
    for client in clients:
        device_id = getattr(client, "device_id", None)
        if ws_ringable(client):
            plan.ws_targets.append(client)
            if device_id:
                ringable_devices.add(device_id)
            continue
        if not getattr(client, "can_report", False):
            continue
        # 后台、不保活的连接：有推送记录的设备改走推送；没有的照旧当 WS 目标（规则 6）。
        if usable(device_id) is None:
            plan.ws_targets.append(client)
            if device_id:
                ringable_devices.add(device_id)
    for device_id, record in devices.items():
        if usable(device_id) is None:
            continue
        if device_id in ringable_devices:
            if record.mode == MODE_RING and record.can_ring(now):
                plan.escalate.append(device_id)
            continue
        if record.mode == MODE_RING:
            plan.push_ring.append(device_id)
        elif record.mode == MODE_NOTIFY:
            plan.push_notice.append(device_id)
    return plan


# ── 推送服务 ───────────────────────────────────────────────


@dataclass(slots=True)
class Presence:
    """``presence {fg, keep}``：App 在不在前台、进程在后台会不会一直活着。"""

    fg: bool
    keep: bool


def parse_presence(raw: object) -> Presence | None:
    if not isinstance(raw, dict):
        return None
    fg, keep = raw.get("fg"), raw.get("keep")
    if not isinstance(fg, bool) or not isinstance(keep, bool):
        return None
    return Presence(fg=fg, keep=keep)


@dataclass(slots=True)
class Registration:
    """校验过的 ``push_register`` 帧。"""

    relay: str
    env: str
    mode: str
    alert_ok: bool
    handles: dict[str, dict[str, str]]
    app: str | None
    # 这台手机收到过、但不是它现在这份登记算出来的 ``g``（见 PushRinger.register）。
    stale_g: frozenset[str] = frozenset()


def parse_register(
    msg: dict, *, allowed_hosts: Iterable[str] = (), allow_insecure: bool = False
) -> tuple[Registration | None, str | None, str | None]:
    """``push_register`` → ``(登记, None, None)``，或 ``(None, push_state 的 status, reason)``。

    帧本身坏了（字段缺、类型错）时 status 是 None：那是 App 的 bug，只记日志不回帧。
    """
    relay, why = check_relay_url(
        msg.get("relay"), allowed_hosts=allowed_hosts, allow_insecure=allow_insecure
    )
    if relay is None:
        if why == "bad_url":
            return None, None, why
        return None, STATE_RELAY_REFUSED, why
    env, mode, alert_ok = msg.get("env"), msg.get("mode"), msg.get("alert_ok")
    if env not in ENVS or mode not in MODES or not isinstance(alert_ok, bool):
        return None, None, "bad_fields"
    raw_handles = msg.get("handles")
    if raw_handles is None:
        raw_handles = []
    if not isinstance(raw_handles, list) or len(raw_handles) > len(HANDLE_KINDS):
        return None, None, "bad_handles"
    handles: dict[str, dict[str, str]] = {}
    for item in raw_handles:
        if not isinstance(item, dict):
            return None, None, "bad_handles"
        kind, handle, secret = item.get("kind"), item.get("handle"), item.get("secret")
        if (
            kind not in HANDLE_KINDS
            or kind in handles
            or not isinstance(handle, str)
            or not _HANDLE_RE.match(handle)
            or not isinstance(secret, str)
            or not _SECRET_RE.match(secret)
        ):
            return None, None, "bad_handles"
        try:
            if len(b64url_decode(secret)) < 16:
                return None, None, "bad_handles"
        except (ValueError, TypeError):
            return None, None, "bad_handles"
        handles[kind] = {"handle": handle, "secret": secret}
    app = msg.get("app")
    app = app.strip()[:MAX_APP_VERSION] if isinstance(app, str) and app.strip() else None
    raw_stale = msg.get("stale_g")
    stale_g = frozenset(
        g
        for g in (raw_stale[:MAX_STALE_FINGERPRINTS] if isinstance(raw_stale, list) else [])
        if isinstance(g, str) and _FINGERPRINT_RE.match(g)
    )
    return Registration(relay, env, mode, alert_ok, handles, app, stale_g), None, None


class PushRinger:
    """把设备表、中继客户端和规划拼起来，给 :class:`~voice_gateway.notifier.WsNotifier` /
    :class:`~voice_gateway.notifier.ReportBroker` 用。"""

    def __init__(
        self,
        store: PushStore,
        client: RelayClient,
        *,
        clock: Callable[[], float] = time.time,
        missed_retry_delays: tuple[float, ...] = MISSED_RETRY_DELAYS,
    ) -> None:
        self.store = store
        self.client = client
        self._clock = clock
        self._missed_retry_delays = tuple(missed_retry_delays)
        # 「未接」通知每个 (task_id, status, device) 只发成一次（进程内；重启后重复一条也由
        # collapse-id 在手机上合并掉）。**发成了才记**。
        self._missed: set[tuple[str, str, str]] = set()
        # 正在发 / 等着重试的那几条。
        self._missed_jobs: dict[tuple[str, str, str], asyncio.Task] = {}
        # 只发通知的轮次：每个 (task_id, status, device) 只发一次。
        self._noticed: set[tuple[str, str, str]] = set()
        self._background: set[asyncio.Task] = set()

    # ── 查询 ──

    def devices(self) -> dict[str, DeviceRecord]:
        return self.store.active_devices()

    def has_active_devices(self) -> bool:
        now = self._clock()
        return any(record.pushable(now) for record in self.devices().values())

    def device_ready(self, device_id: str | None) -> bool:
        record = self.store.get(device_id)
        return record is not None and record.pushable(self._clock())

    def plan(self, clients: Iterable[Any]) -> RingPlan:
        return ring_plan(clients, self.devices(), now=self._clock())

    # ── 登记 ──

    def register(
        self,
        device_id: str,
        registration: Registration,
        *,
        platform: str | None,
        lang: str | None,
    ) -> DeviceRecord:
        now = self._clock()
        previous = self.store.get(device_id)
        record = DeviceRecord(
            relay=registration.relay,
            env=registration.env,
            mode=registration.mode,
            alert_ok=registration.alert_ok,
            handles=registration.handles,
            auth=self.store.auth,
            registered_at=previous.registered_at if previous is not None else now,
            last_seen=now,
            platform=platform,
            lang=lang,
            app=registration.app,
        )
        self.store.upsert(device_id, record)
        self._drop_superseded(device_id, registration.stale_g)
        log.info(
            "手机登记了推送",
            device=device_short(device_id),
            mode=record.mode,
            kinds=record.kinds,
            env=record.env,
            relay=relay_host(record.relay),
            通知权限=record.alert_ok,
        )
        return record

    def _drop_superseded(self, device_id: str, stale_g: frozenset[str]) -> None:
        """删掉这台手机重装之前留下的老记录（2026-12-29）。

        一轮铃按记录各推一条，重装过的手机一轮收好几条。凭什么认定是同一台：``g`` 由那条记录的
        secret 算出来、只跟着推给那条记录的推送走，这台手机报得出它，说明那条推送落到了它手里。
        别的手机的 ``g`` 它报不出来，不会误删。
        """
        if not stale_g:
            return
        for other, record in self.devices().items():
            if other == device_id:
                continue
            for cred in record.handles.values():
                try:
                    match = pairing_fingerprint(cred["secret"]) in stale_g
                except (ValueError, TypeError):
                    continue
                if match:
                    self.store.remove(other)
                    log.info(
                        "同一台手机的老推送记录，删掉",
                        device=device_short(other),
                        现在是=device_short(device_id),
                    )
                    break

    def unregister(self, device_id: str) -> bool:
        removed = self.store.remove(device_id)
        log.info("手机撤销了推送", device=device_short(device_id), 有记录=removed)
        return removed

    # ── 发 ──

    async def ring(self, device_id: str, task_id: str, ring_id: str) -> bool:
        """推送响铃。True = 中继说 APNs 收下了（不代表手机响了）。"""
        record = self.store.get(device_id)
        if record is None or not record.can_ring(self._clock()):
            return False
        kind = record.ring_handle_kind()
        assert kind is not None
        collapse = collapse_for(task_id) if kind == KIND_ALERT else None
        result = await self._push(
            device_id,
            record,
            kind,
            PUSH_RING,
            REASON_RING,
            {"t": task_id, "r": ring_id},
            collapse=collapse,
            task_id=task_id,
            ring_id=ring_id,
        )
        return result.ok

    async def notice(
        self,
        device_id: str,
        reason: str,
        task_id: str | None,
        *,
        collapse: str | None = None,
    ) -> bool:
        result = await self._notice(device_id, reason, task_id, collapse=collapse)
        return result is not None and result.ok

    async def _notice(
        self, device_id: str, reason: str, task_id: str | None, *, collapse: str | None
    ) -> PushResult | None:
        """None = 这台设备此刻发不了通知（没记录 / 没权限 / 限流中），没去碰中继。"""
        record = self.store.get(device_id)
        if record is None or not record.can_notice(self._clock()):
            return None
        data: dict[str, str | int] = {"t": task_id} if task_id else {}
        return await self._push(
            device_id,
            record,
            KIND_ALERT,
            PUSH_NOTICE,
            reason,
            data,
            collapse=collapse,
            task_id=task_id,
            ring_id=None,
        )

    async def notice_round(self, task_id: str, status: str, device_ids: Iterable[str]) -> bool:
        """只发通知的一轮（§2.4「Notify-only rounds」）：每台设备每个 (任务, 状态) 只发一次。

        返回 True = 这一轮发出去了至少一条（分发器别再打扰用户）。都发过了就返回 False，
        不记尝试、不刷屏。
        """
        todo = [d for d in device_ids if (task_id, status, d) not in self._noticed]
        if not todo:
            return False
        reason = notice_reason(status)
        collapse = collapse_for(task_id)
        results = await asyncio.gather(
            *(self.notice(d, reason, task_id, collapse=collapse) for d in todo)
        )
        sent = False
        for device_id, ok in zip(todo, results):
            if ok:
                self._noticed.add((task_id, status, device_id))
                sent = True
        return sent

    def missed(
        self,
        task_id: str,
        status: str,
        device_ids: Iterable[str],
        *,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        """这一轮没人接（或铃根本没推出去）：每台设备每个 (任务, 状态) 发一条「未接」通知。

        后台发，不等。没发成就按 :data:`MISSED_RETRY_DELAYS` 重试；重试前问一次 ``still_wanted``
        （已经念过 / 看过就不发了），同一个任务又响起来时由 :meth:`cancel_missed` 停掉。
        """
        for device_id in device_ids:
            key = (task_id, status, device_id)
            if key in self._missed or key in self._missed_jobs or self.store.get(device_id) is None:
                continue
            job = self.spawn(self._send_missed(key, still_wanted))
            self._missed_jobs[key] = job
            job.add_done_callback(lambda done, key=key: self._forget_missed_job(key, done))

    def _forget_missed_job(self, key: tuple[str, str, str], job: asyncio.Task) -> None:
        if self._missed_jobs.get(key) is job:
            del self._missed_jobs[key]

    def cancel_missed(self, task_id: str) -> None:
        """这个任务又响起来了（或状态变了、是新的一条）：等着重试的「未接」作废。"""
        for key in [k for k in self._missed_jobs if k[0] == task_id]:
            self._missed_jobs.pop(key).cancel()

    async def _send_missed(
        self, key: tuple[str, str, str], still_wanted: Callable[[], Awaitable[bool]] | None
    ) -> None:
        task_id, _, device_id = key
        collapse = collapse_for(task_id)
        for delay in (0.0, *self._missed_retry_delays):
            if delay:
                await asyncio.sleep(delay)
                if still_wanted is not None and not await still_wanted():
                    log.info("「未接」通知不用补发了，已经听过 / 看过", task=task_id)
                    return
            record = self.store.get(device_id)
            if record is None or record.notice_handle_kind() is None:
                return
            result = await self._notice(device_id, REASON_MISSED, task_id, collapse=collapse)
            if result is not None and result.ok:
                self._missed.add(key)
                return
            if result is not None and result.permanent:
                return
        log.warning("「未接」通知一直没发出去，放弃", task=task_id, device=device_short(device_id))

    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def drain(self) -> None:
        """等后台那几条发完（测试用）。"""
        while self._background:
            await asyncio.gather(*list(self._background), return_exceptions=True)
            # 全都已经结束时 gather 不让出控制权，done 回调（从集合里拿掉）就永远跑不到。
            await asyncio.sleep(0)

    async def _push(
        self,
        device_id: str,
        record: DeviceRecord,
        handle_kind: str,
        kind: str,
        reason: str,
        data: dict[str, str | int],
        *,
        collapse: str | None,
        task_id: str | None,
        ring_id: str | None,
    ) -> PushResult:
        cred = record.handles.get(handle_kind)
        if cred is None:
            return PushResult(ok=False, code="no_handle")
        payload = dict(data)
        try:
            payload["g"] = pairing_fingerprint(cred["secret"])
        except (ValueError, TypeError):
            return PushResult(ok=False, code="bad_secret")
        started = time.monotonic()
        try:
            result = await self.client.push(
                record.relay,
                cred["handle"],
                cred["secret"],
                kind=kind,
                reason=reason,
                data=payload,
                collapse=collapse,
            )
        except Exception as exc:  # noqa: BLE001 —— 推送失败不该掀翻响铃
            log.warning(
                "推送出错", device=device_short(device_id), kind=kind, error=type(exc).__name__
            )
            return PushResult(ok=False, code="error")
        fields = {
            "device": device_short(device_id),
            "handle_kind": handle_kind,
            "kind": kind,
            "reason": reason,
            "task": task_id,
            "ring_id": ring_id,
            "relay": relay_host(record.relay),
            "status": result.status,
            "code": result.code,
            "耗时ms": int((time.monotonic() - started) * 1000),
        }
        if result.ok:
            log.info("推送已交给中继", **fields)
            return result
        self._apply(device_id, handle_kind, result, fields)
        return result

    def _apply(self, device_id: str, handle_kind: str, result: PushResult, fields: dict) -> None:
        if result.invalidates_handle:
            log.warning("推送 handle 失效，删掉这一类，等手机重新登记", **fields)
            self.store.drop_handle(device_id, handle_kind)
        elif result.status == 429:
            wait = result.retry_after if result.retry_after is not None else 60.0
            log.warning("推送被中继限流，这台设备先跳过", 秒=wait, **fields)
            self.store.set_retry_after(device_id, self._clock() + wait)
        elif result.is_bug:
            log.error("推送请求被中继拒绝（网关这边的 bug），不重试", **fields)
        elif result.status == 502:
            log.error("推送中继配置有问题（APNs 证书）", **fields)
        elif result.status == 401 and result.code == "clock_skew":
            log.warning("本机时钟和推送中继差太多，校正后还是被拒", **fields)
        else:
            log.warning("推送没发出去（暂时性）", **fields)
