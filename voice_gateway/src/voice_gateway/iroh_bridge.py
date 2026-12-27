# SPDX-License-Identifier: AGPL-3.0-only
"""远程服务的 Python 版（2026-12-27，给 Windows 用）：``python -m voice_gateway.iroh_bridge``。

手机在外面（蜂窝网络）时经 iroh 连到这台电脑：用固定私钥绑一个 iroh endpoint（id 因此固定，配对码里
放的就是它），只收 ALPN ``speech2agent/1``，每条 bi-stream 接一条 TCP 到本机网关，两边原样搬字节。
WS 协议、token 校验、心跳全在两头，桥不懂也不碰。

**Mac 不用这个**：那边是 Swift 写的 ``speech2agent-iroh serve``（``apps/IrohBridge``）。两份的规矩
（ALPN、配置怎么认、状态文件的键名）要一致，改一边要改另一边。

- 配置和网关读同一份（``WS_HOST`` / ``WS_PORT`` / ``WS_AUTH_TOKEN`` / ``IROH_RELAY_URL``）。
  **没设 token 就不开张**：网关绑回环地址时允许空 token，前提是只有本机进得来；桥从 127.0.0.1 连
  网关，等于把这个前提拆了。token 只看有没有，不留值、不写日志。
- 私钥和状态文件在 ``<SPEECH2AGENT_ROOT>/data/iroh/``（Windows 上是 ``%LOCALAPPDATA%\\Ahoy\\data\\iroh``）。
  私钥从不进日志、也不进状态文件。
- 退出码：0 = 被请出去的；:data:`EXIT_NOT_CONFIGURED` = 配置不对或者没装 iroh 包，重来也没用；
  别的 = 意外，启动器会重来。

``iroh`` 这个包只在真要绑 endpoint 时才导入：Mac 和单测都没装它。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import structlog

from . import servicelog
from .buildinfo import service_build, service_version
from .fsperm import restrict_to_user
from .pair import normalize_endpoint_id, normalize_relay

log = structlog.get_logger(__name__)

ALPN = b"speech2agent/1"
KEY_BYTES = 32
CHUNK = 64 * 1024
DEFAULT_PORT = 8092
CONNECT_TIMEOUT = 5.0
# 一个方向结束之后，另一个方向最多再等多久。WS 两头关得都很快；这只防一头消失后另一头永远挂着。
LINGER_SECONDS = 30.0
CLOSE_TIMEOUT = 5.0
EXIT_NOT_CONFIGURED = 78  # sysexits.h 的 EX_CONFIG

STATUS_VERSION = 1


# ── 配置（和 BridgeConfig.swift 对齐）───────────────────


class ConfigError(Exception):
    """开不了张。``str()`` 是给人看的一句话，不含 token。"""


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    gateway_host: str
    gateway_port: int
    relay_url: str | None  # None = n0 公共中继

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> BridgeConfig:
        if not (values.get("WS_AUTH_TOKEN") or "").strip():
            raise ConfigError(
                "The remote service will not start: no connection token (WS_AUTH_TOKEN) is set, so anyone who "
                "learned this computer's remote id could use it."
            )
        raw_port = (values.get("WS_PORT") or "").strip()
        port = DEFAULT_PORT
        if raw_port:
            if not (raw_port.isascii() and raw_port.isdigit() and 1 <= int(raw_port) <= 65535):
                raise ConfigError(f"WS_PORT is not a valid port: {raw_port}")
            port = int(raw_port)
        raw_relay = (values.get("IROH_RELAY_URL") or "").strip()
        relay = normalize_relay(raw_relay) if raw_relay else None
        if raw_relay and relay is None:
            # 不把原值带出来：写错的地址里可能有用户名和密码。
            raise ConfigError("IROH_RELAY_URL is not valid: write it as https://your-relay-address")
        return cls(gateway_host(values.get("WS_HOST")), port, relay)


def gateway_host(ws_host: str | None) -> str:
    """网关在哪个地址上听。没写、通配、回环 → 127.0.0.1；一个具体地址 → 就连那个地址。"""
    host = (ws_host or "").strip()
    if host in ("", "0.0.0.0", "::", "[::]", "localhost", "::1") or host.startswith("127."):
        return "127.0.0.1"
    return host


def config_from_settings() -> BridgeConfig:
    """网关读的那份配置（进程环境变量优先，其次 ``.env``）。"""
    from .config import settings

    return BridgeConfig.from_values({
        "WS_HOST": settings.ws_host,
        "WS_PORT": str(settings.ws_port),
        "WS_AUTH_TOKEN": settings.ws_auth_token,
        "IROH_RELAY_URL": settings.iroh_relay_url,
    })


# ── 路径、私钥 ──────────────────────────────────────────


def bridge_dir(root: Path) -> Path:
    return root / "data" / "iroh"


def key_path(root: Path) -> Path:
    return bridge_dir(root) / "iroh.key"


def status_path(root: Path) -> Path:
    return bridge_dir(root) / "iroh-status.json"


def _private_dir(path: Path) -> None:
    if not path.is_dir():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        restrict_to_user(path, directory=True)


def load_or_create_key(path: Path) -> bytes:
    """读或生成 32 字节私钥，只有当前用户能读。

    读不了（权限、磁盘）就抛 ``OSError``，**不重新生成**：换了私钥，配过对的手机全得重扫。
    """
    try:
        found = path.read_bytes()
    except FileNotFoundError:
        found = None
    if found is not None and len(found) == KEY_BYTES:
        restrict_to_user(path)
        return found
    if found is not None:
        log.warning("私钥文件长度不对，重新生成（手机要重新扫码）", bytes=len(found))
    _private_dir(path.parent)
    key = secrets.token_bytes(KEY_BYTES)
    # 先建空文件（mkstemp 在 POSIX 上就是 0600）、收紧，再写内容，最后换上去：
    # 私钥没有一瞬间是别人读得到的，也不会留下写了一半的。
    fd, tmp = tempfile.mkstemp(prefix=".iroh-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            restrict_to_user(tmp)
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    log.info("生成了新的私钥（远程 id 从此固定；删掉它手机就得重新扫码）", path=str(path))
    return key


# ── 状态文件（键名和 BridgeStatus.swift 一样）───────────


@dataclass(slots=True)
class BridgeStatus:
    endpoint_id: str = ""
    relay_url: str = ""  # 配的自建中继；空 = n0 公共中继
    home_relay: str = ""  # 此刻真正连着的中继
    online: bool = False
    direct_addrs: list[str] = field(default_factory=list)
    error: str = ""
    updated_at: int = 0
    pid: int = 0
    service_version: str = ""
    service_build: str = ""
    version: int = STATUS_VERSION


def write_status(path: Path, status: BridgeStatus) -> None:
    """原子写。失败只记日志：看不到状态是小事，桥不能因此停摆。"""
    status.updated_at = int(time.time())
    status.pid = os.getpid()
    status.service_version = service_version()
    status.service_build = service_build()
    tmp = path.with_suffix(".tmp")
    try:
        _private_dir(path.parent)
        tmp.write_text(json.dumps(asdict(status), indent=2, sort_keys=True), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows：启动器正好开着旧文件在读。它读得很快，等一下再换。
                if attempt == 4:
                    raise
                time.sleep(0.02)
    except OSError as exc:
        log.warning("写状态文件失败", error=exc.__class__.__name__)


# ── 一条流 ↔ 一条 TCP ───────────────────────────────────


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, bi: Any,
               *, linger: float = LINGER_SECONDS) -> None:
    """双向搬运，直到两个方向都结束。**不记内容**（里面有带 token 的 hello 帧）。"""
    send, recv = bi.send(), bi.recv()

    async def to_phone() -> None:
        try:
            while data := await reader.read(CHUNK):
                await send.write_all(data)
            await send.finish()
        except Exception:
            with contextlib.suppress(Exception):
                await send.reset(1)

    async def to_gateway() -> None:
        try:
            while data := await recv.read(CHUNK):
                writer.write(data)
                await writer.drain()
        except Exception:
            pass
        with contextlib.suppress(OSError, RuntimeError):
            writer.write_eof()

    tasks = {asyncio.create_task(to_phone()), asyncio.create_task(to_gateway())}
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.wait(pending, timeout=linger)
    finally:
        cut = [task for task in tasks if not task.done()]
        for task in cut:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()
        if cut:
            # 有一头没自己收尾：告诉手机这条流到此为止。
            for end in (send.reset(1), recv.stop(1)):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(end, CLOSE_TIMEOUT)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(writer.wait_closed(), CLOSE_TIMEOUT)


async def serve_stream(bi: Any, host: str, port: int, who: str) -> None:
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), CONNECT_TIMEOUT)
    except (OSError, TimeoutError) as exc:
        log.warning("连不上网关（网关开着吗？）", phone=who, error=exc.__class__.__name__)
        with contextlib.suppress(Exception):
            await bi.send().reset(2)
        return
    await pipe(reader, writer, bi)
    log.info("一条流结束", phone=who)


# ── endpoint ────────────────────────────────────────────


class Bridge:
    def __init__(self, iroh: Any, config: BridgeConfig, key: bytes, status_file: Path) -> None:
        self._iroh = iroh
        self._config = config
        self._key = key
        self._status_file = status_file
        self.status = BridgeStatus(relay_url=config.relay_url or "")
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _write(self) -> None:
        write_status(self._status_file, self.status)

    def address_changed(self, addr: Any) -> None:
        relay = addr.relay_url() or ""
        if relay != self.status.home_relay:
            log.info("中继变了" if relay else "和中继断了，暂时只有直连地址", relay=relay or "-")
        self.status.home_relay = relay
        self.status.online = bool(relay)
        self.status.direct_addrs = list(addr.direct_addresses())
        self._write()

    async def run(self, stop: asyncio.Event) -> None:
        iroh, config = self._iroh, self._config
        relay_mode = (iroh.RelayMode.custom_from_urls([config.relay_url]) if config.relay_url
                      else iroh.RelayMode.default_mode())
        endpoint = await iroh.Endpoint.bind(iroh.EndpointOptions(
            preset=iroh.preset_n0(), secret_key=self._key, alpns=[ALPN], relay_mode=relay_mode,
        ))
        self.status.endpoint_id = normalize_endpoint_id(str(endpoint.id())) or ""
        if not self.status.endpoint_id:
            raise RuntimeError("iroh returned an endpoint id of an unexpected form")
        self._write()
        log.info("远程服务已启动", id=endpoint.id().fmt_short(), 中继=config.relay_url or "n0",
                 gateway=f"{config.gateway_host}:{config.gateway_port}")

        bridge = self

        class Watcher(iroh.AddrChangeCallback):
            async def on_change(self, addr) -> None:
                bridge.address_changed(addr)

        watch = endpoint.watch_addr(Watcher())  # 句柄释放就不再回调，留着
        accepting = asyncio.create_task(self._accept(endpoint))
        stopping = asyncio.create_task(stop.wait())
        self._spawn(self._online(endpoint))
        try:
            await asyncio.wait({accepting, stopping}, return_when=asyncio.FIRST_COMPLETED)
            if accepting.done():
                accepting.result()
                raise RuntimeError("the iroh endpoint closed by itself")
        finally:
            for task in (accepting, stopping, *self._tasks):
                task.cancel()
            await asyncio.gather(accepting, stopping, *self._tasks, return_exceptions=True)
            for closing in (watch.stop(), endpoint.close()):
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(closing, CLOSE_TIMEOUT)
            self.status.online, self.status.home_relay = False, ""
            self._write()

    async def _online(self, endpoint: Any) -> None:
        await endpoint.online()
        self.address_changed(endpoint.addr())
        log.info("远程服务已上线")

    async def _accept(self, endpoint: Any) -> None:
        while (incoming := await endpoint.accept_next()) is not None:
            self._spawn(self._connection(incoming))

    async def _connection(self, incoming: Any) -> None:
        who = "?"
        try:
            connection = await (await incoming.accept()).connect()
            who = connection.remote_id().fmt_short()
            log.info("手机经 iroh 连上来了", phone=who)
            while True:
                bi = await connection.accept_bi()
                self._spawn(serve_stream(bi, self._config.gateway_host, self._config.gateway_port, who))
        except Exception as exc:
            log.info("一条 iroh 连接结束", phone=who, reason=_why(exc))


async def _run(config: BridgeConfig, root: Path) -> None:
    import iroh

    from .__main__ import install_stop_signals

    debug = os.environ.get("IROH_LOG") == "debug"
    # 地址变化的回调从 iroh 自己的线程打过来，那里没有事件循环：告诉绑定层用这一个。
    iroh.iroh_ffi.uniffi_set_event_loop(asyncio.get_running_loop())
    iroh.set_log_level(iroh.LogLevel.DEBUG if debug else iroh.LogLevel.WARN)
    stop = asyncio.Event()
    install_stop_signals(asyncio.get_running_loop(), stop)
    await Bridge(iroh, config, load_or_create_key(key_path(root)), status_path(root)).run(stop)


def _why(exc: Exception) -> str:
    """异常的那句话。``IrohError`` 的 ``str()`` 是空的，话在它的 ``message()`` 里。"""
    said = getattr(exc, "message", None)
    text = said() if callable(said) else str(exc)
    return f"{exc.__class__.__name__}: {text}" if text else exc.__class__.__name__


def main() -> int:
    from .__main__ import configure_logging
    from .config import _repo_root, settings

    servicelog.prepare_stdio()
    servicelog.redirect_from_env()
    configure_logging(settings.log_level)
    root = _repo_root()

    def refuse(reason: str, code: int) -> int:
        log.error(reason)
        write_status(status_path(root), BridgeStatus(error=reason))
        return code

    try:
        config = config_from_settings()
    except ConfigError as exc:
        return refuse(str(exc), EXIT_NOT_CONFIGURED)
    try:
        import iroh  # noqa: F401
    except (ImportError, OSError) as exc:  # OSError：包在，里面的动态库加载不了
        return refuse(f"The iroh package cannot be loaded ({_why(exc)})", EXIT_NOT_CONFIGURED)
    try:
        asyncio.run(_run(config, root))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        return refuse(f"The remote service stopped ({_why(exc)})", 1)
    log.info("远程服务已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
