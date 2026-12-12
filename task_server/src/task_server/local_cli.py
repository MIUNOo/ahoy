# SPDX-License-Identifier: AGPL-3.0-only
"""本机登录的两家：Claude 和 Codex（2026-11-15，一键「连接」）。

以前要用户自己在 ``.env`` 里写 ``CLAUDE_BIN`` / ``CODEX_BIN``（launchd 给的 PATH 极简，
裸名字找不到），没登录还得开终端敲命令。现在这三件事都在这里：

1. **找命令行**（:func:`discover`）：``.env`` 里配了就只认配的；没配就按 PATH →
   Homebrew → ``~/.local/bin`` → npm 全局 → nvm / volta / bun / pnpm → 桌面 App 自带的
   顺序找。找到的路径缓存住，控制台点「重新检测」才重找（:class:`Locator`）。
2. **查登录状态**：``claude auth status --json`` / ``codex login status``。只看结论
   （登没登、什么套餐、哪个邮箱），**不读凭据文件、不碰 token**。
3. **「连接」**（:class:`LoginFlow`）：在 task-server 里起官方的登录命令
   （``claude auth login`` / ``codex login``），它们自己开浏览器、在本机端口收回调。
   放在 task-server 里跑，是因为凭据要落在**以后真正起 agent 的这个进程**能读到的地方
   （Claude 的钥匙串条目和 ~/.claude、Codex 的 ~/.codex）——这个 LaunchAgent 就是
   同一个用户、同一个图形会话，``open`` 开得了浏览器。

两条命令都实测过（claude 2.1.325、codex-cli 0.160.0）：

- ``claude auth login``：打「Opening browser to sign in…」，自己开浏览器，本机起回调；
  标准输入**必须一直开着**（stdin 一断它就报「Input ended before a code was pasted」退出），
  所以我们给一根 PIPE、从来不写也不关。
- ``codex login``：浏览器 OAuth，本机 1455 端口收回调，登完自己退 0。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from . import osproc, winshim
from .winshim import BatchRefused

log = structlog.get_logger(__name__)

# ── 找命令行 ─────────────────────────────────────────

# 每家：命令名、.env 里的覆盖变量、官方安装命令（控制台「没找到」时给人复制，**不替人装**）。
# 安装命令对过官方文档（2026-11-15）：Claude 推荐原生安装脚本（装到 ~/.local/bin），也可以 npm；
# Codex 官方给 npm 和 Homebrew cask 两种。
INSTALL_COMMANDS: dict[str, tuple[str, ...]] = {
    "claude": (
        "curl -fsSL https://claude.ai/install.sh | bash",
        "npm install -g @anthropic-ai/claude-code",
    ),
    "codex": (
        "npm install -g @openai/codex",
        "brew install --cask codex",
    ),
}
# Windows 上的那一份（2026-12-09）：Claude 官方的 PowerShell 安装脚本（装到 %USERPROFILE%\.local\bin），
# 两家都可以 npm。
INSTALL_COMMANDS_WINDOWS: dict[str, tuple[str, ...]] = {
    "claude": (
        "irm https://claude.ai/install.ps1 | iex",
        "npm install -g @anthropic-ai/claude-code",
    ),
    "codex": ("npm install -g @openai/codex",),
}
ENV_VARS = {"claude": "CLAUDE_BIN", "codex": "CODEX_BIN"}

# launchd 起的进程 PATH 只有 /usr/bin:/bin:/usr/sbin:/sbin。这几个目录按顺序挨个看。
SYSTEM_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")
HOME_DIRS = (".local/bin", ".npm-global/bin", ".volta/bin", ".bun/bin", "Library/pnpm", ".yarn/bin")
# 起子进程时 PATH 至少要有这些（``open`` 开浏览器在 /usr/bin）。
BASE_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")

# ── Windows 上的那几样（2026-12-09）──
# 用户目录下：Claude 原生安装（.local\bin\claude.exe）、npm 全局（AppData\Roaming\npm\codex.cmd）、
# volta、bun、pnpm、scoop、winget 的链接目录。
WINDOWS_HOME_DIRS = (
    ".local\\bin", "AppData\\Roaming\\npm", "AppData\\Local\\Volta\\bin", ".bun\\bin",
    "AppData\\Local\\pnpm", "scoop\\shims", "AppData\\Local\\Microsoft\\WinGet\\Links",
)
# 目录里认的后缀。不带后缀的同名文件是给 Git Bash 用的 sh 脚本，``.ps1`` 也起不来：都不认。
# ``.cmd`` / ``.bat`` 是垫片（npm 装的就是）：**认得、但从不执行**——读出它背后的原生程序来用，
# 读不出来就跳过这一个（见 :mod:`task_server.winshim` 和 :func:`_usable`）。
WINDOWS_EXTS = (".exe", ".cmd", ".bat", ".com")

# Windows 上找 claude 的顺序（2026-12-12，为什么这么排见 WINDOWS.md「Which Claude Code runs」）：
#   1. ``.env`` 里的 CLAUDE_BIN（只认它）；
#   2. 用户自己装的：PATH 里按目录顺序（和在终端里敲 ``claude`` 是同一个），再是那几个固定目录、npm 全局。
#      ``claude.exe`` 直接用；``claude.cmd`` 换成它背后的 ``claude.exe``；
#   3. 都没有 → ``claude-agent-sdk`` 的 Windows 包里自带的 ``claude.exe``（登录状态在用户目录下，各份共用）。
BUNDLED_LABEL = "Ahoy 自带"


def _windows() -> bool:
    return osproc.WINDOWS


def install_commands(name: str) -> tuple[str, ...]:
    """这个系统上的官方安装命令。"""
    table = INSTALL_COMMANDS_WINDOWS if _windows() else INSTALL_COMMANDS
    return table.get(name, ())


def _windows_system_dirs(env: Mapping[str, str]) -> tuple[str, ...]:
    """Node 官方安装包 / nvm-windows 的位置（npm、node 在这里）。"""
    out = [str(Path(env[key]) / "nodejs") for key in ("ProgramFiles", "ProgramW6432") if env.get(key)]
    if env.get("NVM_SYMLINK"):
        out.append(env["NVM_SYMLINK"])
    return tuple(dict.fromkeys(out))


def _windows_base_path(env: Mapping[str, str]) -> tuple[str, ...]:
    """Windows 上 PATH 至少要有的：cmd、PowerShell（``.cmd`` 垫片、开浏览器都靠它们）。"""
    root = env.get("SystemRoot") or env.get("windir") or "C:\\Windows"
    return (
        f"{root}\\System32", root, f"{root}\\System32\\Wbem",
        f"{root}\\System32\\WindowsPowerShell\\v1.0",
    )


def _looks_like_path(text: str) -> bool:
    """配置里写的是路径还是裸名字。POSIX 上就是「带不带 ``/``」；Windows 上反斜杠也算。"""
    return "/" in text or (_windows() and ("\\" in text or text[1:2] == ":"))


def _exe_names(name: str) -> tuple[str, ...]:
    """目录里要找的文件名：POSIX 就是名字本身；Windows 上挨个试可执行后缀。"""
    if not _windows():
        return (name,)
    if Path(name).suffix.lower() in WINDOWS_EXTS:
        return (name,)
    return tuple(name + ext for ext in WINDOWS_EXTS)

VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:[-.][0-9A-Za-z.]+)?")


@dataclass(frozen=True, slots=True)
class Found:
    """找到的那个命令行：绝对路径、从哪找到的（给人看）、版本（查不到是空串）。

    ``path`` 永远是**真正要起的那个程序**：Windows 上找到的是 ``.cmd`` 垫片时，这里是它背后的原生程序，
    ``shim`` 记着垫片在哪（给人看「这是 npm 装的那一份」）。``bundled`` = 用户自己没装（或装的那份起不了），
    用的是 ``claude-agent-sdk`` 自带的那份。
    """

    path: str
    source: str
    version: str = ""
    shim: str = ""
    bundled: bool = False


# 垫片背后的程序起的时候要补的环境变量（codex.js 设的那两个）：路径 → 变量。:func:`cli_env` 用。
_launch_env: dict[str, dict[str, str]] = {}


def refuse_batch(path: str) -> None:
    """Windows 上要起的程序是批处理就抛 :class:`BatchRefused`（``OSError``）。别的系统上什么都不做。

    :func:`discover` 本来就不会给出批处理；这是每个起进程的地方再守一道。
    """
    if _windows() and winshim.is_batch(path):
        raise BatchRefused(f"不执行批处理文件：{Path(path).name}")


def _usable(path: Path, label: str, name: str, skipped: list[str] | None = None) -> Found | None:
    """一个候选 → 能直接起的 :class:`Found`。Windows 上的垫片换成它背后的原生程序；换不了记进 ``skipped``。"""
    if not _is_exe(path):
        return None
    if not (_windows() and winshim.is_batch(str(path))):
        return Found(str(path), label)
    hit = winshim.resolve(path, Path(name).stem.lower())
    if hit is None:
        if skipped is not None and str(path) not in skipped:
            skipped.append(str(path))
        return None
    real, extra = hit
    if extra:
        _launch_env[str(real)] = extra
    return Found(str(real), label, shim=str(path))


def bundled_claude() -> Path | None:
    """``claude-agent-sdk`` 包里自带的 ``claude.exe``（Windows x64 的包里有，约 380 MB）。没有 = None。

    只在 Windows 上当兜底用：macOS 上找命令行的规矩不变。不 import SDK（只问它装在哪）。
    """
    if not _windows():
        return None
    import importlib.util

    try:
        spec = importlib.util.find_spec("claude_agent_sdk")
    except (ImportError, ValueError):
        return None
    if spec is None or not spec.origin:
        return None
    exe = Path(spec.origin).parent / "_bundled" / "claude.exe"
    return exe if exe.is_file() and winshim.is_pe(exe) else None


def _is_exe(path: Path) -> bool:
    try:
        if _windows():
            # Windows 没有可执行位（os.X_OK 对什么文件都是真）：看后缀。
            return path.is_file() and path.suffix.lower() in WINDOWS_EXTS
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _version_key(text: str) -> tuple:
    """``v22.11.0`` / ``2.1.325`` → 可比较的元组。认不出的排最后。"""
    nums = re.findall(r"\d+", text)
    return tuple(int(n) for n in nums) if nums else (-1,)


def _nvm_dirs(home: Path) -> list[Path]:
    root = home / ".nvm" / "versions" / "node"
    try:
        versions = [p for p in root.iterdir() if p.is_dir()]
    except OSError:
        return []
    return [p / "bin" for p in sorted(versions, key=lambda p: _version_key(p.name), reverse=True)]


def _app_candidates(name: str, home: Path, apps: Iterable[Path]) -> list[tuple[Path, str]]:
    """桌面 App 自带的命令行。

    - Claude 桌面版把 Claude Code 放在 ``~/Library/Application Support/Claude/claude-code/<版本>/<hash>/
      claude.app/Contents/MacOS/claude``（这台机器上实测有），取最新的版本；
    - Codex 桌面版是 ``Codex.app/Contents/Resources/codex``。
    """
    out: list[tuple[Path, str]] = []
    if _windows():
        return out  # 这两个位置都是 macOS 的；Windows 桌面版把命令行放在哪还没核实过，不猜。
    if name == "claude":
        root = home / "Library" / "Application Support" / "Claude" / "claude-code"
        try:
            versions = sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: _version_key(p.name), reverse=True)
        except OSError:
            versions = []
        for v in versions:
            with contextlib.suppress(OSError):
                for build in sorted(v.iterdir()):
                    out.append((build / "claude.app" / "Contents" / "MacOS" / "claude", "Claude 桌面版自带"))
    elif name == "codex":
        for base in apps:
            out.append((base / "Codex.app" / "Contents" / "Resources" / "codex", "Codex 桌面版自带"))
    return out


_npm_prefix_cache: dict[str, str | None] = {}


def npm_global_bin(env: Mapping[str, str] | None = None, home: Path | None = None) -> str | None:
    """``npm prefix -g`` + ``/bin``。要起一次 npm（node 进程，几百毫秒），整个进程只问一次。

    先看 ``NPM_CONFIG_PREFIX``；npm 本身也要按上面那几个目录去找（launchd 的 PATH 里没有）。
    """
    env = os.environ if env is None else env
    prefix = env.get("NPM_CONFIG_PREFIX") or env.get("npm_config_prefix")
    if prefix:
        return _npm_bin_of(prefix)
    key = "npm"
    if key in _npm_prefix_cache:
        return _npm_prefix_cache[key]
    home = home or Path.home()
    system_dirs = _windows_system_dirs(env) if _windows() else SYSTEM_DIRS
    npm = _which("npm", env.get("PATH", "")) or next(
        (
            str(Path(d) / n)
            for d in (*system_dirs, *(str(p) for p in _nvm_dirs(home)))
            for n in _exe_names("npm")
            if _is_exe(Path(d) / n)
        ),
        None,
    )
    result: str | None = None
    argv = _npm_argv(npm) if npm else None
    if npm and argv:
        try:
            done = subprocess.run(
                [*argv, "prefix", "-g"], capture_output=True, timeout=5, check=False,
                env={**env, "PATH": cli_path_env(npm, env.get("PATH"))},
            )
            text = done.stdout.decode("utf-8", "replace").strip()
            if done.returncode == 0 and os.path.isabs(text):
                result = _npm_bin_of(text)
        except (OSError, subprocess.SubprocessError):
            result = None
    _npm_prefix_cache[key] = result
    return result


def _npm_argv(npm: str) -> list[str] | None:
    """怎么起 npm。Windows 上 ``npm.cmd`` 是批处理，不执行：改起它旁边的 ``node.exe`` + ``npm-cli.js``
    （``npm.cmd`` 自己做的就是这件事）。找不到这两样 = None（不问了，默认的 ``%APPDATA%\\npm`` 本来就在固定目录里）。"""
    if not (_windows() and winshim.is_batch(npm)):
        return [npm]
    folder = Path(npm).parent
    node, script = folder / "node.exe", folder / "node_modules" / "npm" / "bin" / "npm-cli.js"
    if node.is_file() and script.is_file():
        return [str(node), str(script)]
    return None


def _npm_bin_of(prefix: str) -> str:
    """npm 全局前缀 → 放命令的目录：POSIX 是 ``<前缀>/bin``，Windows 上就是前缀本身。"""
    return str(Path(prefix)) if _windows() else str(Path(prefix) / "bin")


def candidates(
    name: str,
    *,
    env: Mapping[str, str],
    home: Path,
    npm_bin: str | None = None,
    apps: Iterable[Path] = (Path("/Applications"),),
    system_dirs: Iterable[str] = SYSTEM_DIRS,
) -> list[tuple[Path, str]]:
    """没配覆盖时按什么顺序找：(路径, 从哪来)。PATH 由 :func:`discover` 先看。"""
    if _windows() and system_dirs is SYSTEM_DIRS:
        system_dirs = _windows_system_dirs(env)
    dirs: list[tuple[Path, str]] = [(Path(d), d) for d in system_dirs]
    home_dirs = WINDOWS_HOME_DIRS if _windows() else HOME_DIRS
    # 按 ``\\`` 拆开再拼：Windows 上结果一样，别的系统上（测试）也是一层一层的目录。
    dirs += [(home.joinpath(*d.split("\\")), f"~/{d}") for d in home_dirs]
    if npm_bin:
        dirs.append((Path(npm_bin), "npm 全局"))
    if name == "claude":
        # 老版本 `claude migrate-installer` 装的「本地版」。
        dirs.append((home / ".claude" / "local", "~/.claude/local"))
    dirs += [(d, "nvm") for d in _nvm_dirs(home)]
    out = [(d / n, label) for d, label in dirs for n in _exe_names(name)]
    out += _app_candidates(name, home, [*apps, home / "Applications"])
    return out


class CliNotFound(Exception):
    """配了覆盖但那个路径不在。``str()`` 是给人看的中文。"""


def discover(
    name: str,
    configured: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    npm_bin: object = None,
    auto_npm: bool = True,
    apps: Iterable[Path] = (Path("/Applications"),),
    system_dirs: Iterable[str] = SYSTEM_DIRS,
    skipped: list[str] | None = None,
    bundled: Callable[[], Path | None] | None = None,
) -> Found | None:
    """找 ``name``（claude / codex）这个命令行。找不到 = None。

    Windows 上给出的永远是能直接起的原生程序（见 :class:`Found`）；找到了但起不了的垫片记进
    ``skipped``（给人看「找到了这个、但用不了」）。``bundled`` 给出 SDK 自带的 claude（默认
    :func:`bundled_claude`，只有 Windows 上、只有找 ``claude`` 时才用）。

    ``configured`` 是 ``.env`` 里的 ``CLAUDE_BIN`` / ``CODEX_BIN``：

    - 写的是路径（带 ``/``）→ **只认它**，不在就抛 :class:`CliNotFound`。静默换成别处找到的
      那个，会让「我明明指定了另一个」变成查不出来的谜；
    - 写的是别的裸名字 → 只按这个名字找；
    - 没写 / 写的就是默认名 → 全套自动找。
    """
    env = os.environ if env is None else env
    home = home or Path.home()
    want = (configured or "").strip() or name
    if _looks_like_path(want):
        p = Path(want).expanduser()
        if p.is_file():
            label = ENV_VARS.get(name, "配置")
            if _windows() and winshim.is_batch(str(p)):
                hit = _usable(p, label, name)
                if hit is None:
                    raise CliNotFound(
                        f"{label} 指的 {want} 是批处理文件，不能直接执行，也找不到它背后的程序："
                        "改成 .exe 的路径，或者删掉这一行让它自动找"
                    )
                return hit
            return Found(str(p), label)
        raise CliNotFound(f"{ENV_VARS.get(name, name)} 指的 {want} 不存在：改一下 .env，或者删掉这一行让它自动找")
    hit = _on_path(want, env.get("PATH", ""), skipped)
    if hit:
        return hit
    if npm_bin is None and auto_npm and want == name:
        # 最后才问 npm（要起一个 node 进程）：前面几个固定目录先看。
        hit = _first_exe(candidates(want, env=env, home=home, apps=apps, system_dirs=system_dirs), want, skipped)
        if hit:
            return hit
        npm_bin = npm_global_bin(env, home)
    hit = _first_exe(candidates(  # type: ignore[arg-type]
        want, env=env, home=home, npm_bin=npm_bin, apps=apps, system_dirs=system_dirs
    ), want, skipped)
    if hit is None and _windows() and want == name == "claude":
        exe = (bundled or bundled_claude)()
        if exe is not None:
            return Found(str(exe), BUNDLED_LABEL, bundled=True)
    return hit


def _which(name: str, path: str) -> str | None:
    """PATH 里找，给出文件路径（Windows 上可能是垫片：要起它请用 :func:`_on_path`）。

    Windows 上自己按目录顺序找，不用 ``shutil.which``：那个会先看当前目录。只看绝对路径的目录；
    一个目录里按后缀顺序（``.exe`` 先于 ``.cmd``）——和在终端里敲这个名字找到的是同一个。
    同目录下不带后缀的那个是给 Git Bash 的 sh 脚本，不认。
    """
    if not _windows():
        return shutil.which(name, path=path)
    for folder in (path or "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        for candidate in _exe_names(name):
            hit = Path(folder) / candidate
            if _is_exe(hit):
                return str(hit)
    return None


def _on_path(name: str, path: str, skipped: list[str] | None = None) -> Found | None:
    """PATH 里第一个**起得了**的。Windows 上遇到解不开的垫片就接着往后看。"""
    if not _windows():
        hit = shutil.which(name, path=path)
        return Found(hit, "PATH") if hit else None
    for folder in (path or "").split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue
        for candidate in _exe_names(name):
            found = _usable(Path(folder) / candidate, "PATH", name, skipped)
            if found is not None:
                return found
    return None


def _first_exe(rows: list[tuple[Path, str]], name: str = "", skipped: list[str] | None = None) -> Found | None:
    for path, label in rows:
        found = _usable(path, label, name or path.name, skipped)
        if found is not None:
            return found
    return None


def cli_path_env(binary: str, current: str | None = None) -> str:
    """起这个命令行时用的 PATH：它自己的目录（和符号链接指向的目录）放最前面，再补上系统目录。

    nvm / npm 装的 codex 是 ``#!/usr/bin/env node`` 的脚本，PATH 里没有 node 就起不来；
    登录命令要靠 ``/usr/bin/open`` 开浏览器。
    """
    parts: list[str] = []
    p = Path(binary)
    parts.append(str(p.parent))
    with contextlib.suppress(OSError):
        real = p.resolve()
        if real.parent != p.parent:
            parts.append(str(real.parent))
    # 分隔符跟系统走：Windows 是 ``;``（按 ``:`` 切会把 ``C:\\…`` 的盘符切开）。
    parts += [x for x in (current or "").split(os.pathsep) if x]
    parts += list(_windows_base_path(os.environ) if _windows() else BASE_PATH)
    return os.pathsep.join(dict.fromkeys(parts))


def cli_env(binary: str, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """起 claude / codex 时的环境：PATH 见 :func:`cli_path_env`；USER / LOGNAME / HOME 缺了就补上。

    实测：没有 USER 时 ``claude auth status`` 找不到钥匙串里的登录，报「没登录」。
    launchd 一般会给，这里兜个底。
    """
    env = dict(os.environ if base is None else base)
    env["PATH"] = cli_path_env(binary, env.get("PATH"))
    if _windows():
        # 垫片背后的程序：补上垫片那一层本来会设的变量。
        for key, value in _launch_env.get(binary, {}).items():
            env.setdefault(key, value)
        # Windows 没有 pwd 模块，也不靠 USER / HOME：命令行认的是 USERPROFILE / APPDATA，系统一定给。
        # 调用方传了一份精简的环境时，把这几个从进程环境补上（没有 SystemRoot 连 socket 都建不了）。
        for key in ("SystemRoot", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "USERNAME", "PATHEXT", "TEMP", "TMP"):
            if key not in env and os.environ.get(key):
                env[key] = os.environ[key]
        return env
    import pwd

    with contextlib.suppress(KeyError, OSError):
        me = pwd.getpwuid(os.getuid())
        env.setdefault("USER", me.pw_name)
        env.setdefault("LOGNAME", me.pw_name)
        env.setdefault("HOME", me.pw_dir)
    return env


def read_version(binary: str, *, timeout: float = 5.0) -> str:
    """``<bin> --version`` 的版本号。查不到给空串（不影响能不能用）。"""
    try:
        refuse_batch(binary)
        done = subprocess.run(
            [binary, "--version"], capture_output=True, timeout=timeout, check=False,
            env=cli_env(binary),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    m = VERSION_RE.search((done.stdout + b" " + done.stderr).decode("utf-8", "replace"))
    return m.group(0) if m else ""


class Locator:
    """找到的路径缓存在这里：每次起 agent 都要问，不能每次都扫一遍目录、起一次 npm。

    缓存的路径没了（用户卸载 / 升级换了位置）就自动重找；控制台「重新检测」调 :meth:`forget`。
    """

    def __init__(
        self,
        *,
        finder: Callable[..., Found | None] = discover,
        versioner: Callable[[str], str] = read_version,
    ) -> None:
        self._finder = finder
        self._versioner = versioner
        self._cache: dict[tuple[str, str], Found] = {}
        self._skipped: dict[tuple[str, str], tuple[str, ...]] = {}
        self._versions: dict[str, str] = {}
        self._announced: set[tuple[str, str]] = set()

    def find(self, name: str, configured: str | None = None) -> Found | None:
        key = (name, (configured or "").strip())
        hit = self._cache.get(key)
        if hit is not None and Path(hit.path).exists():
            return hit
        # 没找到的不缓存：用户刚装上，下一次问就该找得到（npm 的前缀另有缓存，不会每次起 npm）。
        # 「自带的那份」也不缓存：它只是兜底，用户装了自己的，下一次就该换过去。
        skipped: list[str] = []
        try:
            if self._finder is discover:
                hit = discover(name, configured, skipped=skipped)
            else:
                hit = self._finder(name, configured)
        finally:
            self._skipped[key] = tuple(skipped)
        if hit is None:
            self._cache.pop(key, None)
            return None
        if not hit.version:
            if hit.path not in self._versions:
                self._versions[hit.path] = self._versioner(hit.path)
            hit = dataclasses.replace(hit, version=self._versions[hit.path])
        if hit.bundled:
            self._cache.pop(key, None)
            if key in self._announced:
                return hit
            self._announced.add(key)
        else:
            self._cache[key] = hit
            self._announced.discard(key)
        log.info(
            "找到命令行", name=name, path=hit.path, source=hit.source, version=hit.version,
            shim=hit.shim or None, skipped=len(skipped) or None,
        )
        return hit

    def skipped(self, name: str, configured: str | None = None) -> tuple[str, ...]:
        """上一次找的时候「找到了、但起不了」的垫片（Windows；先调 :meth:`find`）。"""
        return self._skipped.get((name, (configured or "").strip()), ())

    def path(self, name: str, configured: str | None = None) -> str | None:
        """只要路径。配错了（:class:`CliNotFound`）也当没找到。"""
        try:
            hit = self.find(name, configured)
        except CliNotFound:
            return None
        return hit.path if hit else None

    def forget(self) -> None:
        self._cache.clear()
        self._skipped.clear()
        self._versions.clear()
        self._announced.clear()
        _npm_prefix_cache.clear()


# 整个进程共用一个：执行器、登录状态、控制台都问它。
LOCATOR = Locator()


# ── 登录状态 ─────────────────────────────────────────

MISSING = "missing"
LOGGED_OUT = "logged_out"
CONNECTED = "connected"
UNKNOWN = "unknown"

_PLAN_NAMES = {"pro": "Pro", "max": "Max", "team": "Team", "enterprise": "Enterprise", "free": "Free"}


@dataclass(frozen=True, slots=True)
class AuthStatus:
    """``state``：missing / logged_out / connected / unknown（老版本没有查状态的命令）。

    ``account``：给人看的一句（「Pro 账号」「ChatGPT 账号」「API Key」），``email`` 有就带。
    """

    state: str
    account: str = ""
    email: str = ""


def parse_claude_status(returncode: int, output: str) -> AuthStatus:
    """``claude auth status --json``（2.1.325 实测）::

        {"loggedIn": true, "authMethod": "claude.ai", "email": "…", "subscriptionType": "pro", …}

    没登录是 ``loggedIn: false``。老版本没有这条子命令（退非 0、不是 JSON）→ unknown。
    这份 JSON 里没有 token；我们也只取这几个字段。
    """
    text = (output or "").strip()
    start = text.find("{")
    data = None
    if start >= 0:
        with contextlib.suppress(ValueError):
            data = json.loads(text[start:text.rfind("}") + 1])
    if not isinstance(data, dict):
        if "not logged in" in text.lower():
            return AuthStatus(LOGGED_OUT)
        return AuthStatus(UNKNOWN)
    if not data.get("loggedIn"):
        return AuthStatus(LOGGED_OUT)
    method = str(data.get("authMethod") or "").lower()
    plan = str(data.get("subscriptionType") or data.get("planTier") or "").lower()
    if plan:
        account = f"{_PLAN_NAMES.get(plan, plan.capitalize())} 账号"
    elif "console" in method:
        account = "Console 账号"
    elif "key" in method:
        account = "API Key"
    else:
        account = "已登录"
    email = data.get("email")
    return AuthStatus(CONNECTED, account, email if isinstance(email, str) else "")


def codex_status(login: str | None) -> AuthStatus:
    """:class:`task_server.providers.CodexLogin` 的结论 → :class:`AuthStatus`。"""
    if login == MISSING:
        return AuthStatus(MISSING)
    if login == "chatgpt":
        return AuthStatus(CONNECTED, "ChatGPT 账号")
    if login == "apikey":
        return AuthStatus(CONNECTED, "API Key")
    if login:
        return AuthStatus(CONNECTED, "已登录")
    return AuthStatus(LOGGED_OUT)


CLAUDE_STATUS_TTL = 10.0


class ClaudeAuth:
    """这台 Mac 上 ``claude`` 登录了没有（``claude auth status --json``，约 0.3 秒，缓存 10 秒）。"""

    def __init__(
        self,
        configured: str | None = "claude",
        *,
        locator: Locator = LOCATOR,
        clock: Callable[[], float] = time.monotonic,
        runner: Callable[[list[str]], tuple[int, str]] | None = None,
    ) -> None:
        self._configured = configured
        self._locator = locator
        self._clock = clock
        self._runner = runner or _run_status
        self._cached: tuple[AuthStatus, float] | None = None

    def status(self) -> AuthStatus:
        now = self._clock()
        if self._cached is not None and self._cached[1] > now:
            return self._cached[0]
        value = self._probe()
        self._cached = (value, now + CLAUDE_STATUS_TTL)
        return value

    def forget(self) -> None:
        self._cached = None

    def _probe(self) -> AuthStatus:
        binary = self._locator.path("claude", self._configured)
        if binary is None:
            return AuthStatus(MISSING)
        code, output = self._runner([binary, "auth", "status", "--json"])
        if code < 0:
            return AuthStatus(UNKNOWN)
        return parse_claude_status(code, output)


def _run_status(argv: list[str]) -> tuple[int, str]:
    try:
        refuse_batch(argv[0])
        done = subprocess.run(
            argv, capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL,
            env=cli_env(argv[0]),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("查登录状态失败", cli=Path(argv[0]).name, error=exc.__class__.__name__)
        return -1, ""
    return done.returncode, (done.stdout + b"\n" + done.stderr).decode("utf-8", "replace")


# ── 「连接」：起官方登录命令 ──────────────────────────

LOGIN_TIMEOUT = 300.0
# 状态已经是「已连接」了，再给登录命令这么久自己收尾退出，过了就替它关掉。
LOGIN_GRACE = 15.0
LOGIN_POLL = 3.0

IDLE = "idle"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"

_URL_RE = re.compile(r"https://[^\s'\"<>]+")
# 看着像 token 的长串一律抹掉：报错原文要给人看，不能带出任何凭据。
_SECRETISH = re.compile(r"[A-Za-z0-9_\-\.=+/]{32,}")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")


def redact(text: str) -> str:
    return _SECRETISH.sub("…", _ANSI.sub("", text or ""))


def explain_login_failure(output: str) -> str:
    """登录命令退了非 0：输出 → 一句中文。"""
    low = (output or "").lower()
    if re.search(r"address already in use|eaddrinuse|port .*in use|1455", low):
        return "登录要用的本机端口被占着（可能另一个登录还开着）：关掉它再点一次「连接」"
    if re.search(r"cancel|denied|access_denied|interrupted", low):
        return "登录被取消了"
    if re.search(r"timed? ?out|timeout", low):
        return "登录超时了，再点一次「连接」"
    if re.search(r"network|connect|enotfound|getaddrinfo|dns", low):
        return "连不上登录服务器，检查一下网络"
    tail = next((line.strip() for line in reversed(redact(output).splitlines()) if line.strip()), "")
    return f"登录没成功：{tail[:160]}" if tail else "登录没成功"


@dataclass(slots=True)
class LoginState:
    state: str = IDLE
    message: str = ""
    # 登录命令打出来的那个地址：浏览器没自己开的话，控制台给一个「点这里」。
    url: str = ""
    started: float = 0.0
    finished: float = 0.0

    def view(self, now: float) -> dict:
        elapsed = int((self.finished or now) - self.started) if self.started else 0
        return {"state": self.state, "message": self.message, "url": self.url, "elapsed": elapsed}


Spawner = Callable[[list[str], dict[str, str]], "asyncio.Future[asyncio.subprocess.Process]"]


async def _spawn(argv: list[str], env: dict[str, str]) -> asyncio.subprocess.Process:
    refuse_batch(argv[0])
    return await asyncio.create_subprocess_exec(
        *argv,
        # stdin 给一根管子、一直开着：claude auth login 读到 EOF 会当成「放弃粘贴」退出。
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env=env,
        # 自成一组，取消 / 超时的时候连它起的子进程一起收（见 osproc）。
        **osproc.own_group_kwargs(),
    )


class LoginFlow:
    """一家的「连接」：同一时间最多一个登录进程。

    ``argv()`` 给出这一次要跑的命令（找不到命令行时返回 None）；``check()`` 查此刻登没登上
    （会被丢进线程里跑，它自己起进程）。``forget()`` 在登录结束后清掉状态缓存。
    """

    def __init__(
        self,
        name: str,
        argv: Callable[[], list[str] | None],
        check: Callable[[], AuthStatus],
        *,
        forget: Callable[[], None] = lambda: None,
        spawner: Callable[..., object] = _spawn,
        timeout: float = LOGIN_TIMEOUT,
        grace: float = LOGIN_GRACE,
        poll: float = LOGIN_POLL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self._argv = argv
        self._check = check
        self._forget = forget
        self._spawner = spawner
        self._timeout = timeout
        self._grace = grace
        self._poll = poll
        self._clock = clock
        self._state = LoginState()
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._output = ""

    @property
    def running(self) -> bool:
        return self._state.state == RUNNING

    def view(self) -> dict:
        return self._state.view(self._clock())

    async def start(self) -> dict:
        if self.running:
            return self.view()
        argv = self._argv()
        if argv is None:
            self._state = LoginState(FAILED, f"这台 Mac 上找不到 {self.name} 命令行，先装上再连接")
            return self.view()
        env = cli_env(argv[0])
        # 别让一把环境里的 API Key 盖过这次登录（Claude 会优先用 ANTHROPIC_API_KEY）。
        env.pop("ANTHROPIC_API_KEY", None)
        self._output = ""
        try:
            self._proc = await self._spawner(argv, env)  # type: ignore[misc]
        except OSError as exc:
            log.warning("起登录命令失败", cli=self.name, error=exc.__class__.__name__)
            self._state = LoginState(FAILED, f"{self.name} 的登录命令起不来")
            return self.view()
        self._state = LoginState(RUNNING, "浏览器里登录中…", started=self._clock())
        log.info("开始登录", cli=self.name)
        self._task = asyncio.create_task(self._watch())
        return self.view()

    async def cancel(self) -> dict:
        if not self.running:
            return self.view()
        self._finish(CANCELLED, "已取消")
        # 先停看守的那个 task，再关进程：反过来的话它会看到进程退了，把「已取消」改成「失败」。
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        await self._stop()
        log.info("登录取消了", cli=self.name)
        return self.view()

    async def close(self) -> None:
        """task-server 退出时：还在跑的登录进程一起关掉。"""
        if self.running:
            await self.cancel()

    # ── 内部 ──

    def _finish(self, state: str, message: str) -> None:
        self._state.state = state
        self._state.message = message
        self._state.finished = self._clock()

    async def _read(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        with contextlib.suppress(Exception):
            async for raw in proc.stdout:
                line = raw.decode("utf-8", "replace")
                self._output = (self._output + line)[-8192:]
                if not self._state.url:
                    m = _URL_RE.search(_ANSI.sub("", line))
                    if m:
                        self._state.url = m.group(0).rstrip(".,)")

    async def _watch(self) -> None:
        proc = self._proc
        assert proc is not None
        reader = asyncio.create_task(self._read())
        deadline = self._clock() + self._timeout
        connected_at: float | None = None
        try:
            while True:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=self._poll)
                    break
                except TimeoutError:
                    pass
                now = self._clock()
                if now >= deadline:
                    await self._stop()
                    self._finish(FAILED, f"等了 {int(self._timeout // 60)} 分钟还没登完，已经停了：再点一次「连接」")
                    log.info("登录超时", cli=self.name)
                    return
                # 已经登上了但命令还挂着（等用户关浏览器页之类）：给一会儿，再替它关。
                self._forget()
                status = await asyncio.to_thread(self._check)
                if status.state == CONNECTED:
                    connected_at = connected_at or now
                    if now - connected_at >= self._grace:
                        await self._stop()
                        break
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(reader, timeout=2)
            self._forget()
            status = await asyncio.to_thread(self._check)
            if status.state == CONNECTED:
                self._finish(SUCCEEDED, f"已连接{('：' + status.account) if status.account else ''}")
                log.info("登录好了", cli=self.name)
            elif proc.returncode == 0:
                self._finish(FAILED, "登录窗口结束了，但还是没登上：再点一次「连接」")
            else:
                self._finish(FAILED, explain_login_failure(self._output))
                log.info("登录失败", cli=self.name, code=proc.returncode)
        finally:
            if not reader.done():
                reader.cancel()

    async def _stop(self) -> None:
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        await osproc.stop_group(proc)


# ── 两家合在一起：控制台那几行背后的东西 ──────────────


@dataclass(slots=True)
class LocalAgents:
    """Claude、Codex 这两家「本机登录」的：在哪、什么版本、登没登、正在连接没有。

    ``codex_state`` 是 :meth:`task_server.providers.CodexLogin.state`（共用它的缓存），
    ``codex_forget`` 清那份缓存。
    """

    claude_bin: str | None = "claude"
    codex_bin: str | None = "codex"
    locator: Locator = field(default_factory=lambda: LOCATOR)
    claude_auth: ClaudeAuth | None = None
    codex_state: Callable[[], str | None] = lambda: None
    codex_forget: Callable[[], None] = lambda: None
    spawner: Callable[..., object] = _spawn
    flows: dict[str, LoginFlow] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.claude_auth is None:
            self.claude_auth = ClaudeAuth(self.claude_bin, locator=self.locator)
        self.flows = {
            "claude": LoginFlow(
                "claude",
                lambda: self._argv("claude", ["auth", "login"]),
                lambda: self.status("claude"),
                forget=self.claude_auth.forget,
                spawner=self.spawner,
            ),
            "codex": LoginFlow(
                "codex",
                lambda: self._argv("codex", ["login"]),
                lambda: self.status("codex"),
                forget=self.codex_forget,
                spawner=self.spawner,
            ),
        }

    def _configured(self, name: str) -> str | None:
        return self.claude_bin if name == "claude" else self.codex_bin

    def _argv(self, name: str, args: list[str]) -> list[str] | None:
        path = self.locator.path(name, self._configured(name))
        return [path, *args] if path else None

    def status(self, name: str) -> AuthStatus:
        if name == "claude":
            assert self.claude_auth is not None
            return self.claude_auth.status()
        return codex_status(self.codex_state())

    def view(self, name: str) -> dict:
        """``GET /providers`` 里那一行的 ``local``。没有 token、没有凭据文件的任何内容。"""
        problem = ""
        try:
            found = self.locator.find(name, self._configured(name))
        except CliNotFound as exc:
            found, problem = None, str(exc)
        status = self.status(name) if found else AuthStatus(MISSING)
        return {
            "state": status.state,
            "account": status.account,
            "email": status.email,
            "path": found.path if found else "",
            "source": found.source if found else "",
            "version": found.version if found else "",
            # Windows（2026-12-12）：``path`` 是真正要起的程序；``shim`` 是它出自哪个 npm 垫片，
            # ``bundled`` = 用的是随 Ahoy 带的那份，``unusable`` = 找到了但起不了的垫片。
            "shim": found.shim if found else "",
            "bundled": bool(found and found.bundled),
            "unusable": list(self.locator.skipped(name, self._configured(name))),
            "problem": problem,
            "install": list(install_commands(name)),
            "login": self.flows[name].view(),
        }

    def redetect(self) -> None:
        """「重新检测」：路径、版本、登录状态全部现查。"""
        self.locator.forget()
        assert self.claude_auth is not None
        self.claude_auth.forget()
        self.codex_forget()

    async def start_login(self, name: str) -> dict:
        return await self.flows[name].start()

    async def cancel_login(self, name: str) -> dict:
        return await self.flows[name].cancel()

    async def close(self) -> None:
        for flow in self.flows.values():
            await flow.close()


__all__ = [
    "CONNECTED",
    "INSTALL_COMMANDS",
    "LOCATOR",
    "LOGGED_OUT",
    "MISSING",
    "UNKNOWN",
    "AuthStatus",
    "ClaudeAuth",
    "CliNotFound",
    "Found",
    "LocalAgents",
    "Locator",
    "LoginFlow",
    "candidates",
    "cli_env",
    "cli_path_env",
    "codex_status",
    "discover",
    "explain_login_failure",
    "install_commands",
    "parse_claude_status",
    "read_version",
    "redact",
]
