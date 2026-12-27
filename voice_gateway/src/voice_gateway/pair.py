# SPDX-License-Identifier: AGPL-3.0-only
"""在终端里出配对码（2026-12-09）：``python -m voice_gateway.pair``。

macOS 上配对码由 Ahoy.app 画出来。没有 App 的地方（Windows、Linux，或者只跑服务的 Mac）用这条命令：
打印配对链接，并把它画成二维码，iPhone 用系统相机一扫就连上。

链接的格式和 App 出的**一字不差**（``apps/Speech2Agent/Sources/Shared/Protocol/PairingLink.swift``）::

    speech2agent://pair?v=1&host=<这台电脑的地址>&port=<WS_PORT>&token=<WS_AUTH_TOKEN>
                       [&iroh=<远程 id>[&relay=<自建中继>]]

- ``host``：默认是这台电脑的局域网 IPv4（只认 RFC1918 私网：10/8、172.16/12、192.168/16）。手机只收
  私网 IPv4、``*.local``、``*.ts.net`` 三类地址，别的会被拒；``--host`` 可以指定（同样只收这三类）。
- ``port`` / ``token``：读 ``.env`` 的 ``WS_PORT`` / ``WS_AUTH_TOKEN``（和网关读的是同一份配置）。
- ``iroh`` / ``relay``：可选，手机不在同一个网络时经 iroh 连（见 ``iroh_bridge``）。没有时链接和以前一字不差。

**连接密钥只出现在这条命令的输出里**（链接和二维码就是为了把它交给手机）。它不进日志，这个模块也
不往别处写。在别人看得到屏幕的地方、或者会被录下来的终端（CI）里别跑它。

不出码的情况（和 App 的 ``PairingReadiness`` 一个意思）：没设 ``WS_AUTH_TOKEN``；网关只监听本机
（``WS_HOST`` 是 127.0.0.1 / localhost / ::1）；找不到可用的局域网地址。
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import sys
from dataclasses import dataclass
from urllib.parse import quote

from . import qr

SCHEME = "speech2agent"
ACTION = "pair"
VERSION = "1"
DEFAULT_PORT = 8092

KIND_LAN = "lan"
KIND_TAILNET = "tailnet"

_HOST_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-")
_LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})


class PairingError(Exception):
    """出不了码。``str()`` 是给人看的一句话，**不含连接密钥**。"""


# ── 链接（和 PairingLink.swift 对齐）────────────────────


def normalize_host(host: str) -> str:
    """小写、去两头空白、去掉末尾的点（Tailscale 给的 FQDN 带点）。"""
    return host.strip(" ").lower().rstrip(".")


def _octets(host: str) -> list[int] | None:
    parts = host.split(".")
    if len(parts) != 4:
        return None
    out = []
    for part in parts:
        if not part or len(part) > 3 or not (part.isascii() and part.isdigit()) or int(part) > 255:
            return None
        out.append(int(part))
    return out


def is_private_ipv4(host: str) -> bool:
    """RFC1918：10/8、172.16/12、192.168/16。Tailscale 的 100.64/10 不算（手机不收裸的 100.x）。"""
    o = _octets(host)
    if o is None:
        return False
    return o[0] == 10 or (o[0] == 172 and 16 <= o[1] <= 31) or (o[0] == 192 and o[1] == 168)


def _is_hostname(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    return all(
        label and len(label) <= 63 and label[0] != "-" and label[-1] != "-" and set(label) <= _HOST_CHARS
        for label in host.split(".")
    )


def host_kind(raw: str) -> str | None:
    """手机收不收这个地址：私网 IPv4 / ``*.local`` → lan；``*.ts.net`` → tailnet；别的 None。"""
    host = normalize_host(raw)
    if _octets(host) is not None:
        return KIND_LAN if is_private_ipv4(host) else None
    if not _is_hostname(host):
        return None
    if host.endswith(".ts.net") and len(host) > len(".ts.net"):
        return KIND_TAILNET
    if host.endswith(".local") and len(host) > len(".local"):
        return KIND_LAN
    return None


_ENDPOINT_ID = re.compile(r"[0-9a-f]{64}")
_RELAY = re.compile(
    r"https://(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::(?P<port>[0-9]{1,5}))?"
    r"(?:/(?:[A-Za-z0-9._~!$&()*+,;=:@/-]|%[0-9A-Fa-f]{2})*)?",
    re.IGNORECASE | re.ASCII,
)


def normalize_endpoint_id(raw: str) -> str | None:
    """iroh endpoint id：64 位十六进制，规整成小写（``IrohEndpointID.normalize``）。不对 → None。"""
    text = raw.strip(" ").lower()
    return text if _ENDPOINT_ID.fullmatch(text) else None


def normalize_relay(raw: str) -> str | None:
    """自建中继：只收 ``https://主机[:端口][/路径]``、最长 200 字。不对（含空的）→ None。

    比手机的 ``RelayAddress.check`` 略严（只收 ASCII）：手机收到不合规矩的中继会拒掉整张码，
    所以这边放行的必须是那边一定收的。
    """
    text = raw.strip()
    found = _RELAY.fullmatch(text) if len(text) <= 200 else None
    if found is None or int(found["port"] or 443) > 65535:
        return None
    return text


def _encode(value: str) -> str:
    # 只留非保留字符 A-Z a-z 0-9 - . _ ~，其余百分号编码（和 Swift 那边的字符集一样）。
    return quote(value, safe="")


@dataclass(frozen=True, slots=True)
class PairingLink:
    host: str
    port: int
    token: str
    iroh: str | None = None  # 这台电脑的 iroh endpoint id
    relay: str | None = None  # 自建中继；只在有 iroh 时有意义

    def __post_init__(self) -> None:
        object.__setattr__(self, "host", normalize_host(self.host))
        # 和 PairingLink.swift 的 init 一样：不合格的丢掉，没有 id 就不带中继。
        iroh = normalize_endpoint_id(self.iroh or "")
        object.__setattr__(self, "iroh", iroh)
        object.__setattr__(self, "relay", normalize_relay(self.relay or "") if iroh else None)

    @property
    def url(self) -> str:
        items = [("v", VERSION), ("host", self.host), ("port", str(self.port)), ("token", self.token)]
        if self.iroh:
            items.append(("iroh", self.iroh))
            if self.relay:
                items.append(("relay", self.relay))
        return f"{SCHEME}://{ACTION}?" + "&".join(f"{k}={_encode(v)}" for k, v in items)

    @property
    def gateway_url(self) -> str:
        return f"ws://{self.host}:{self.port}"


def redacted(url: str) -> str:
    """日志里能写的样子：token 换成 ``***``。"""
    head, sep, query = url.partition("?")
    if not sep:
        return url
    parts = [("token=***" if part.lower().startswith("token=") else part) for part in query.split("&")]
    return head + "?" + "&".join(parts)


# ── 这台电脑的局域网地址 ────────────────────────────────


def pick_lan_ipv4(candidates: list[str]) -> str | None:
    """候选地址里第一个 RFC1918 私网 IPv4（链路本地 169.254、Tailscale 的 100.x、公网地址都不要）。"""
    for address in candidates:
        if is_private_ipv4(address):
            return address
    return None


def local_ipv4_candidates() -> list[str]:
    """这台电脑的 IPv4：先是「往外走默认用哪块网卡」的那个，再是主机名解析出来的。不发任何包。"""
    out: list[str] = []
    try:
        # UDP 的 connect 只是选路，不发包。192.0.2.1 是文档保留地址（RFC 5737）。
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))
            out.append(probe.getsockname()[0])
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            out.append(info[4][0])
    except OSError:
        pass
    return list(dict.fromkeys(out))


# ── 出码 ────────────────────────────────────────────────


def build_link(*, token: str, port: int, bind_host: str = "", host: str | None = None,
               candidates: list[str] | None = None, iroh: str | None = None,
               relay: str | None = None) -> PairingLink:
    """凑出配对链接；出不了就抛 :class:`PairingError`（说明里不含密钥）。"""
    if not token:
        raise PairingError(
            "WS_AUTH_TOKEN is not set, so the phone could not authenticate. Add one to .env:\n"
            '  python -c "import secrets; print(\'WS_AUTH_TOKEN=\' + secrets.token_urlsafe(32))"\n'
            "then restart the gateway and run this command again."
        )
    if bind_host.strip().lower() in _LOOPBACK_BINDS:
        raise PairingError(
            f"The gateway only listens on this computer (WS_HOST={bind_host.strip()}), so a phone cannot reach it. "
            "Set WS_HOST=0.0.0.0 in .env (or remove the line) and restart the gateway."
        )
    if not 1 <= port <= 65535:
        raise PairingError(f"WS_PORT is not a valid port: {port}")
    if host is not None:
        if host_kind(host) is None:
            raise PairingError(
                f"The phone will not accept the address {normalize_host(host)!r}: it only takes a private IPv4 "
                "(10.x, 172.16-31.x, 192.168.x), a *.local name or a *.ts.net name."
            )
        return PairingLink(host, port, token, iroh, relay)
    address = pick_lan_ipv4(local_ipv4_candidates() if candidates is None else candidates)
    if address is None:
        raise PairingError(
            "Could not find a private LAN IPv4 address on this computer (10.x, 172.16-31.x or 192.168.x). "
            "Connect to the same Wi-Fi as the phone, or pass --host <address>."
        )
    return PairingLink(address, port, token, iroh, relay)


def enable_ansi(stream) -> bool:
    """这个输出认不认颜色转义。Windows 的老控制台要先打开「虚拟终端」模式；不是终端一律不认。"""
    try:
        if not stream.isatty():
            return False
    except (AttributeError, ValueError):
        return False
    if os.name != "nt":
        return os.environ.get("TERM", "") not in ("", "dumb")
    try:
        import ctypes
        import msvcrt

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = msvcrt.get_osfhandle(stream.fileno())  # type: ignore[attr-defined]
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            return False
        # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(ctypes.c_void_p(handle), mode.value | 0x0004))
    except Exception:
        return False


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m voice_gateway.pair",
        description=(
            "Print the Ahoy pairing link and draw it as a QR code. Scan it with the iPhone camera. "
            "The output contains the connection secret (WS_AUTH_TOKEN): do not run it where the screen "
            "or the terminal log is shared."
        ),
    )
    parser.add_argument("--host", help="address the phone should connect to (default: this computer's LAN IPv4)")
    parser.add_argument("--no-qr", action="store_true", help="print only the link")
    parser.add_argument(
        "--style", choices=[qr.STYLE_ANSI, qr.STYLE_BLOCKS, qr.STYLE_ASCII],
        help="how to draw the code (default: ansi on a colour terminal, otherwise blocks)",
    )
    parser.add_argument(
        "--invert", action="store_true",
        help="for blocks/ascii on a light-background terminal (they assume a dark background)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, *, settings=None, out=None, candidates: list[str] | None = None,
         iroh: str | None = None, relay: str | None = None) -> int:
    args = _parse_args(argv)
    out = sys.stdout if out is None else out
    if settings is None:
        from .config import settings as loaded

        settings = loaded
    try:
        link = build_link(
            token=(settings.ws_auth_token or "").strip(),
            port=int(settings.ws_port),
            bind_host=settings.ws_host or "",
            host=args.host,
            candidates=candidates,
            iroh=iroh,
            relay=relay,
        )
    except PairingError as exc:
        print(f"Cannot make a pairing code: {exc}", file=sys.stderr)
        return 1
    # 配对码要有 Unicode 方块：输出编码不认就换成问号，不让它崩（那时用 --style ascii）。
    with_errors = getattr(out, "reconfigure", None)
    if with_errors is not None:
        try:
            out.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass
    print(f"Pair the Ahoy app with this computer ({link.host}:{link.port}).", file=out)
    print("Scan the code with the iPhone camera, or open this link on the phone:", file=out)
    print("", file=out)
    print(link.url, file=out)
    if not args.no_qr:
        style = args.style or (qr.STYLE_ANSI if enable_ansi(out) else qr.STYLE_BLOCKS)
        print("", file=out)
        print(qr.render(qr.encode(link.url, level="M"), style, invert=args.invert), file=out)
        print("", file=out)
        print("If the camera does not recognise the code, try --style blocks --invert, or --style ascii.", file=out)
    print("The link contains the connection secret. Do not share it.", file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
