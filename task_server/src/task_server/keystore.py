# SPDX-License-Identifier: AGPL-3.0-only
"""在 Windows 凭据管理器里存、删、查 Ahoy 用的密钥（2026-12-09，Windows 移植第一期）。

macOS 上这些密钥由 Ahoy.app 存进登录钥匙串。Windows 上还没有界面，用这条命令::

    python -m task_server.keystore set provider deepseek    # 某个 AI 接口的 Key（id 见 GET /providers）
    python -m task_server.keystore set volc                 # 火山的 Access Token
    python -m task_server.keystore set bark                 # Bark 的 Key
    python -m task_server.keystore delete provider deepseek
    python -m task_server.keystore status                   # 哪几条存了（只说有没有，不显示内容）

``set`` 在终端里会提示输入（不回显）；也可以从标准输入喂进来（``Get-Content key.txt | python -m …``）。
**密钥不走命令行参数**（会留在 shell 历史和进程列表里），这条命令也从不把它打印出来。

存进去的位置和服务读的位置是同一张表：AI 接口是 ``speech2agent.provider/<id>``
（:data:`task_server.providers.KEYCHAIN_SERVICE`），火山和 Bark 和网关的
``voice_gateway.keychain_secrets.SECRETS`` 一致（两边的单测各钉一份）。
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys

from . import wincred
from .providers import CLAUDE, KEYCHAIN_SERVICE, PRESETS

# 名字 → (service, account)。和 voice_gateway.keychain_secrets.SECRETS 的后两列一字不差。
FIXED_ITEMS: dict[str, tuple[str, str]] = {
    "volc": ("speech2agent.volc", "access_token"),
    "bark": ("speech2agent.bark", "key"),
}
_PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class UsageError(Exception):
    pass


def locate(kind: str, provider_id: str | None = None) -> tuple[str, str]:
    """命令行上的名字 → 凭据管理器里的 (service, account)。"""
    if kind == "provider":
        if not provider_id or not _PROVIDER_ID.match(provider_id):
            raise UsageError("provider needs an id such as: deepseek, kimi, glm, minimax, codex, custom")
        return KEYCHAIN_SERVICE, provider_id
    if provider_id:
        raise UsageError(f"{kind} takes no id")
    if kind not in FIXED_ITEMS:
        raise UsageError(f"unknown item: {kind}")
    return FIXED_ITEMS[kind]


def known_items() -> list[tuple[str, tuple[str, str]]]:
    """``status`` 列哪些：出厂的每个接口 + 火山 + Bark。"""
    # Claude 用本机登录，没有 Key；Codex 的 Key 是可选的（也可以用本机登录），照列。
    rows = [(f"provider {p.id}", (KEYCHAIN_SERVICE, p.id)) for p in PRESETS if p.id != CLAUDE]
    rows += [(name, where) for name, where in FIXED_ITEMS.items()]
    return rows


def read_secret(stdin=None, prompt=getpass.getpass) -> str:
    """终端里提示输入（不回显）；不是终端就读标准输入的第一行。"""
    stdin = sys.stdin if stdin is None else stdin
    if stdin is not None and stdin.isatty():
        value = prompt("Secret (input hidden): ")
    else:
        value = stdin.readline() if stdin is not None else ""
    return value.strip().lstrip("﻿")


def main(argv: list[str] | None = None, *, store=wincred, stdin=None, out=None) -> int:
    out = sys.stdout if out is None else out
    parser = argparse.ArgumentParser(
        prog="python -m task_server.keystore",
        description="Store Ahoy's secrets in the Windows Credential Manager. The secret is never printed.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("set", "delete"):
        p = sub.add_parser(name)
        p.add_argument("kind", choices=["provider", *FIXED_ITEMS])
        p.add_argument("id", nargs="?")
    sub.add_parser("status")
    args = parser.parse_args(argv)

    if not store.available():
        print("This command is for Windows. On macOS the Ahoy app stores these in the login keychain.", file=out)
        return 2
    try:
        if args.command == "status":
            for label, (service, account) in known_items():
                state = "stored" if store.exists(service, account) else "-"
                print(f"{label:<24} {state}", file=out)
            return 0
        service, account = locate(args.kind, args.id)
        if args.command == "delete":
            removed = store.delete(service, account)
            print("deleted" if removed else "nothing stored under that name", file=out)
            return 0
        secret = read_secret(stdin)
        if not secret:
            print("no secret given; nothing stored", file=out)
            return 1
        store.write(service, account, secret)
        print(f"stored as {store.target_name(service, account)} in the Windows Credential Manager", file=out)
        return 0
    except UsageError as exc:
        print(f"error: {exc}", file=out)
        return 2
    except (OSError, ValueError) as exc:
        # 只说哪一步、什么错，不带密钥。
        print(f"error: {exc.__class__.__name__}: {exc}", file=out)
        return 1


if __name__ == "__main__":
    sys.exit(main())
