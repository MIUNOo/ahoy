# SPDX-License-Identifier: AGPL-3.0-only
"""Windows：``.cmd`` / ``.bat`` 垫片背后真正的程序（2026-12-12）。

npm（还有 pnpm、yarn）在 Windows 上把全局命令装成一个 ``<名字>.cmd``。这种文件**不能直接起**：
``CreateProcess`` 遇到批处理会悄悄改成 ``cmd.exe /c …``，而 cmd.exe 会把整条命令行重新解析一遍——
参数里的 ``&`` ``|`` ``%VAR%`` ``"`` 都可能变成命令，没有可靠的转义办法（``claude-agent-sdk`` 因此
直接拒绝 ``.cmd``，是对的）。我们起命令行时带的参数里有接口地址、模型名、会话 id 这些运行时才有的值，
所以规矩是：**任何地方都不执行批处理文件**。

要用 npm 装的那一份，就**读**垫片（不运行它）、找出它最后要起的那个程序，直接起那个程序：

- Claude Code 的 npm 包（实测 2.1.346）：``bin/claude.exe`` 就是原生程序——安装时由 ``install.cjs`` 从
  ``@anthropic-ai/claude-code-win32-x64/claude.exe`` 拷过来（没跑安装脚本时它只是个占位文件，不是 PE）；
- Codex 的 npm 包（实测 0.177.3）：垫片起的是 ``node bin/codex.js``，后者只做一件事——找到
  ``@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/bin/codex.exe`` 起它（老版本在
  ``vendor/<三元组>/codex/codex.exe``），并设 ``CODEX_MANAGED_BY_NPM`` / ``CODEX_MANAGED_PACKAGE_ROOT``。

这里只做字符串和「文件在不在」的判断，POSIX 上照样能跑（测试靠这个）。
"""

from __future__ import annotations

import platform
import re
from pathlib import Path

BATCH_EXTS = (".bat", ".cmd")
# 垫片都很小（几百字节）；超过这么大的不读，当成看不懂。
MAX_SHIM_BYTES = 64 * 1024

# 垫片里带引号的路径：``"%dp0%\node_modules\…"``（npm 的 cmd-shim）、``"%~dp0\…"``（pnpm、老 npm）。
_RELATIVE = re.compile(r'"%(?:~dp0|dp0%)[\\/]*([^"%\r\n]+)"', re.IGNORECASE)
# 少数垫片写的是绝对路径。
_ABSOLUTE = re.compile(r'"([A-Za-z]:[\\/][^"%\r\n]+)"')
# 垫片里出现但不是「要起的那个程序」的：解释器。
_INTERPRETERS = {"node.exe", "node", "bun.exe", "sh.exe", "pwsh.exe", "powershell.exe"}


class BatchRefused(OSError):
    """要执行的是批处理文件。继承 ``OSError``：各处「命令起不来」的收场本来就接它。"""


def is_batch(path: str) -> bool:
    """路径里有没有哪一段以 ``.bat`` / ``.cmd`` 结尾（看每一段、冒号两边、去掉结尾的点和空格）。

    和 ``claude-agent-sdk`` 的判断是同一套宽松规则：宁可多拒，不漏。在哪个系统上都只看字符串。
    """
    return any(
        segment.rstrip(". ").lower().endswith(BATCH_EXTS)
        for component in str(path).replace("\\", "/").split("/")
        for segment in component.split(":")
    )


def is_pe(path: Path) -> bool:
    """是不是一个 Windows 原生程序（文件头 ``MZ``）。npm 包里没跑安装脚本时的占位文件不是。"""
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"MZ"
    except OSError:
        return False


def _arches(machine: str | None = None) -> tuple[str, ...]:
    """这台机器优先用哪种原生包：``x64`` / ``arm64``。ARM 机器上 x64 的也能跑（系统自带转译）。"""
    machine = (machine or platform.machine() or "").lower()
    return ("arm64", "x64") if machine in ("arm64", "aarch64") else ("x64", "arm64")


_TRIPLES = {"x64": "x86_64-pc-windows-msvc", "arm64": "aarch64-pc-windows-msvc"}


def shim_targets(shim: Path) -> list[Path]:
    """垫片里写到的程序 / 脚本路径（按出现顺序，去掉解释器）。读不了、太大、看不懂 = 空表。"""
    try:
        if shim.stat().st_size > MAX_SHIM_BYTES:
            return []
        text = shim.read_bytes().decode("utf-8", "replace")
    except OSError:
        return []
    found: list[tuple[int, Path]] = []
    for match in _RELATIVE.finditer(text):
        found.append((match.start(), shim.parent / match.group(1).replace("\\", "/")))
    for match in _ABSOLUTE.finditer(text):
        found.append((match.start(), Path(match.group(1))))
    out: list[Path] = []
    for _, path in sorted(found, key=lambda row: row[0]):
        if path.name.lower() not in _INTERPRETERS and path not in out:
            out.append(path)
    return out


def _package_root(target: Path) -> Path | None:
    """脚本所在的 npm 包的根（往上找 ``package.json``，最多四层）。"""
    current = target.parent
    for _ in range(4):
        if (current / "package.json").is_file():
            return current
        if current.parent == current:
            break
        current = current.parent
    return None


def native_candidates(name: str, root: Path, machine: str | None = None) -> list[Path]:
    """npm 包根目录 → 原生程序可能在的位置（先本机架构）。"""
    out: list[Path] = []
    if name == "claude":
        out.append(root / "bin" / "claude.exe")
        for arch in _arches(machine):
            package = f"claude-code-win32-{arch}"
            out.append(root / "node_modules" / "@anthropic-ai" / package / "claude.exe")
            out.append(root.parent / package / "claude.exe")
    elif name == "codex":
        for arch in _arches(machine):
            package, triple = f"codex-win32-{arch}", _TRIPLES[arch]
            for base in (root / "node_modules" / "@openai" / package, root.parent / package, root):
                for sub in ("bin", "codex"):
                    out.append(base / "vendor" / triple / sub / "codex.exe")
    return out


def resolve(shim: Path, name: str, *, machine: str | None = None) -> tuple[Path, dict[str, str]] | None:
    """垫片 → (真正的原生程序, 起它时要补的环境变量)。找不到 = None。**不运行垫片。**

    ``name`` 是 claude / codex；别的名字只认「垫片直接起一个 .exe」这一种。
    """
    for target in reversed(shim_targets(shim)):
        try:
            if not target.is_file():
                continue
            real = target.resolve()
        except OSError:
            continue
        if real.suffix.lower() == ".exe" and is_pe(real):
            return real, {}
        root = _package_root(real)
        if root is None:
            continue
        for candidate in native_candidates(name, root, machine):
            if candidate.is_file() and is_pe(candidate):
                env = {}
                if name == "codex":
                    # codex.js 起原生程序时设的那两个（见模块开头）。
                    env = {"CODEX_MANAGED_BY_NPM": "1", "CODEX_MANAGED_PACKAGE_ROOT": str(root)}
                return candidate, env
    return None


__all__ = ["BatchRefused", "is_batch", "is_pe", "native_candidates", "resolve", "shim_targets"]
