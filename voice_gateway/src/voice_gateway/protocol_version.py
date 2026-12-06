# SPDX-License-Identifier: AGPL-3.0-only
"""App ↔ 网关的协议版本（2026-12-06，见 docs/2026-12-06-Mac下载即用设计.md §6）。

``capabilities`` 照旧是功能开关（「认不认某种帧」）；这里的 ``PROTOCOL`` 只在**不兼容**的改动时加一。

- C→S ``hello.app = {version, build, protocol}``：App 报自己是哪一版。可选——TestFlight 182/188
  和现在的 Mac App 都不带，当 protocol 0。
- S→C 握手后那帧 ``capabilities`` 带 ``server = {version, build, protocol, min_client_protocol}``。
- ``status`` 帧的每一行（报了 ``app`` 的连接）带 ``app``；``status`` 本身带 ``version`` / ``build``。

不匹配时网关这边（§6.2）：
- 报了 ``app`` 且 ``protocol < MIN_CLIENT_PROTOCOL`` → ``error {code: "client_too_old"}`` +
  close 4005，客户端别重试（同 4003）；
- 没报 ``app`` = protocol 0，第一阶段**一律放行**（不管 ``MIN_CLIENT_PROTOCOL`` 是多少）；
- App 比网关新（``protocol > PROTOCOL``）→ 只记一行日志，照常服务，靠 ``capabilities`` 降级。

``MIN_CLIENT_PROTOCOL = 0``：今天什么都不拒。两边的常量和帧形状钉在仓库根的
``protocol/version.json``（Swift 那边 ``ProtocolVersion`` 对着同一个文件测）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .buildinfo import service_build, service_version

PROTOCOL = 1
MIN_CLIENT_PROTOCOL = 0

# 拒掉太旧的客户端时的 close code 和 error code。4005 和 4003 一样：客户端看到就别自动重试。
CLOSE_CLIENT_TOO_OLD = 4005
ERROR_CODE_CLIENT_TOO_OLD = "client_too_old"

_FIELD = re.compile(r"^[A-Za-z0-9._+-]{1,32}$")
_MAX_PROTOCOL = 10_000


@dataclass(frozen=True)
class ClientApp:
    """``hello.app``，清洗过的。``version`` / ``build`` 不合规就是 None；``protocol`` 缺省 0。"""

    version: str | None
    build: str | None
    protocol: int

    def as_dict(self) -> dict[str, object]:
        return {"version": self.version, "build": self.build, "protocol": self.protocol}


def _field(raw: object) -> str | None:
    if isinstance(raw, str) and _FIELD.match(raw.strip()):
        return raw.strip()
    return None


def parse_client_app(raw: object) -> ClientApp | None:
    """``hello.app`` → :class:`ClientApp`。没带、不是对象 → None（当老 App，protocol 0）。

    它会进 ``status`` 帧和日志，所以只收短的安全字符；``protocol`` 只收非负整数（``True`` 不算）。
    """
    if not isinstance(raw, dict):
        return None
    proto = raw.get("protocol")
    if isinstance(proto, bool) or not isinstance(proto, int) or not 0 <= proto <= _MAX_PROTOCOL:
        proto = 0
    return ClientApp(version=_field(raw.get("version")), build=_field(raw.get("build")), protocol=proto)


def client_protocol(app: ClientApp | None) -> int:
    return app.protocol if app is not None else 0


def client_too_old(app: ClientApp | None) -> bool:
    """该不该拒。没报 ``app`` 的一律放行（第一阶段，§6.2）。"""
    return app is not None and app.protocol < MIN_CLIENT_PROTOCOL


def client_newer(app: ClientApp | None) -> bool:
    """App 的协议比这个网关新：照常服务，只记一笔（App 那边会提示更新 Mac）。"""
    return client_protocol(app) > PROTOCOL


def server_info() -> dict[str, object]:
    """``capabilities.server``。"""
    return {
        "version": service_version(),
        "build": service_build(),
        "protocol": PROTOCOL,
        "min_client_protocol": MIN_CLIENT_PROTOCOL,
    }
