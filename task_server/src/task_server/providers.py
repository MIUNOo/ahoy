# SPDX-License-Identifier: AGPL-3.0-only
"""多接口（2026-11-05，docs/2026-11-05-多接口.md）：会话可以跑在别家的模型上。

做法是**复用同一个 Claude Code agent**，只把它连的地址换掉：DeepSeek / Kimi /
智谱 / 千问 / MiniMax / OpenRouter 都有 Anthropic 兼容的接口，给 CLI 设上
``ANTHROPIC_BASE_URL`` + ``ANTHROPIC_AUTH_TOKEN`` + 模型名就行。权限按钮、diff、
发图这些全在 agent 那一层，一点不用动。

三条规矩：

1. **接口建会话时选、钉在会话上**（用户定的）。中途不换：换了的话 resume 回来的
   是另一家模型写的上下文，各家对工具调用格式的细节理解不一样，出事了也说不清是
   谁的锅。要换就开新会话。
2. **Key 只在这台 Mac 的登录钥匙串里**（``security`` 命令读，见 :class:`KeychainKeys`）。
   不落 SQLite、不落 JSON、不进日志、不进 argv——只经环境变量交给 claude 子进程。
   手机只知道「有哪几家可选」（id + 名字），永远拿不到 Key。
3. **Claude（本机登录）这条路一个字节都不变**：不传 env、不改 model。老会话没有
   provider 列 = Claude。

非机密的配置（模型名、自定义地址、默认用哪家）存在 ``data/providers.json``，
Mac 控制台经 HTTP 改它（和自动批准的状态文件一个路数）。

``kind``：``claude_code``（上面这些）和 ``codex``（2026-11-14，第二期，
docs/2026-11-14-接入Codex.md）。Codex 不是「换个地址的 Claude Code」，而是另一个
agent（OpenAI 的 ``codex app-server``），执行器按 kind 分流到 :mod:`task_server.codex_runner`。
它默认用这台 Mac 上 ``codex login`` 的账号（和 Claude 的本机登录一样），也可以在控制台
填一把 OpenAI API Key（同样只进钥匙串）。
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import structlog

from . import i18n as _i18n
from .i18n import LANG_ZH, for_this_computer, is_en, localize_name, t

if TYPE_CHECKING:
    from .local_cli import LocalAgents

log = structlog.get_logger(__name__)

CLAUDE = "claude"
CUSTOM = "custom"

KIND_CLAUDE_CODE = "claude_code"
# 第二期（2026-11-14）：OpenAI Codex，另一个 runner（codex_runner.py）。
KIND_CODEX = "codex"
CODEX = "codex"
# Codex 用 API Key 时交给 codex 子进程的环境变量名（codex_runner 用 -c 配一个自定义的
# model_provider，env_key 指向它）。Key 不进 argv、不落 ~/.codex。
CODEX_KEY_ENV = "S2A_OPENAI_API_KEY"
# 查 ``codex login status`` 要起一个进程，缓存一会儿（新建会话页、列表都要问）。
CODEX_LOGIN_TTL = 10.0
# launchd 给的 PATH 极简：找 codex / claude 的事交给 local_cli.discover（2026-11-15）。

# 钥匙串里的条目：service 固定，account = 接口 id。Mac App 写，task-server 读。
KEYCHAIN_SERVICE = "speech2agent.provider"
SECURITY_BIN = "/usr/bin/security"

# 查「填没填 Key」要起一次 security 进程。新建会话页、会话列表都要问，缓存几秒。
KEY_PRESENCE_TTL = 5.0


@dataclass(frozen=True, slots=True)
class Preset:
    """一家接口的出厂设置。地址和模型名都对过官方文档（2026-11-05），见方案文档。

    ``small_model``：CLI 里「小模型」那一档（起标题、子 agent、haiku 别名）用哪个。
    不设的话 CLI 会去要 ``claude-haiku-*``，有的家会映射、有的家直接 400。
    ``vision``：这家的默认模型看不看得了图。看不了的会话不收图（见 api.upload_image）。
    """

    id: str
    name: str
    base_url: str = ""
    model: str = ""
    small_model: str = ""
    vision: bool = False
    kind: str = KIND_CLAUDE_CODE
    # 控制台上那一行的说明（哪里拿 Key）。
    hint: str = ""

    @property
    def needs_key(self) -> bool:
        return self.id not in (CLAUDE, CODEX)


# 顺序就是控制台和新建会话页上的顺序。
PRESETS: tuple[Preset, ...] = (
    Preset(id=CLAUDE, name="Claude", vision=True, hint="用这台 Mac 上 claude 登录的账号"),
    # api-docs.deepseek.com/quick_start/agent_integrations/claude_code：flash 收图，v4-pro 不收。
    Preset(
        id="deepseek",
        name="DeepSeek",
        base_url="https://api.deepseek.com/anthropic",
        model="deepseek-flash[1m]",
        small_model="deepseek-flash",
        vision=True,
        hint="platform.deepseek.com 申请",
    ),
    # platform.kimi.com/docs/guide/claude-code-kimi。官方把 haiku 档配成 kimi-k2.7-code，
    # 但它要求必须开思考、否则 400——起标题那种小请求不开思考，所以小模型也用 k3。
    Preset(
        id="kimi",
        name="Kimi",
        base_url="https://api.moonshot.cn/anthropic",
        model="kimi-k3[1m]",
        small_model="kimi-k3",
        vision=True,
        hint="platform.kimi.com 申请",
    ),
    # docs.bigmodel.cn/cn/guide/develop/claude。看图要另装它家的视觉 MCP，这里当看不了。
    Preset(
        id="glm",
        name="智谱 GLM",
        base_url="https://open.bigmodel.cn/api/anthropic",
        model="glm-5.2",
        small_model="glm-4.7",
        hint="open.bigmodel.cn 申请",
    ),
    # help.aliyun.com/zh/model-studio/claude-code（北京地域按量付费）。Coding Plan 的地址
    # 不一样（coding.dashscope.aliyuncs.com），用那个就走「自定义」。文档没说收不收图，当看不了。
    Preset(
        id="qwen",
        name="通义千问",
        base_url="https://dashscope.aliyuncs.com/apps/anthropic",
        model="qwen3.7-max",
        small_model="qwen3.6-flash",
        hint="百炼控制台申请（北京地域）",
    ),
    # platform.minimax.cn/docs/token-plan/claude-code（国内站，老域名 api.minimaxi.com 已迁到 .cn）。
    # 2026-12-12 重查：这页现在各档都配 MiniMax-M4[1m]（并设 CLAUDE_CODE_AUTO_COMPACT_WINDOW=524288），
    # 不再提 M3.1-Flash。出厂默认**先没换**：手上没有 MiniMax 的 Key，M4 没实测过，而且那个压缩窗口的
    # 变量我们现在不设。M4 已经在可选的模型里（models.BUILTIN）；换默认是要人拍板的事。
    Preset(
        id="minimax",
        name="MiniMax",
        base_url="https://api.minimax.cn/anthropic",
        model="MiniMax-M3.1-Flash[1m]",
        small_model="MiniMax-M3.1-Flash",
        hint="platform.minimax.cn 申请",
    ),
    # openrouter.ai/docs/guides/guides/claude-code-integration：地址是 /api，不带 /v1。
    # 默认模型是它转发的 Claude；换成别家模型的话「看图」以那家为准。
    Preset(
        id="openrouter",
        name="OpenRouter",
        base_url="https://openrouter.ai/api",
        model="~anthropic/claude-sonnet-latest",
        small_model="~anthropic/claude-haiku-latest",
        vision=True,
        hint="openrouter.ai 申请",
    ),
    Preset(id=CUSTOM, name="自定义", hint="任何 Anthropic 兼容的地址"),
    # Codex（2026-11-14）。默认模型对过 codex 0.160.0 app-server 的 model/list（isDefault，
    # 收图）；不同账号能用的不一样，控制台可改。Key 可选：不填就用本机 codex login。
    # 2026-12-13：默认换成官方日常推荐的 gpt-6.2-sol（要 codex 0.166.0 以上）。装着的 CLI 太老跑不了它的，
    # 默认按内置表的版本要求退到它跑得了的最新那个同档模型（0.160.0 → gpt-6.1-sol），见
    # ``ProviderRegistry.default_model_of`` / ``models.codex_default_for``。用户存过的模型不动。
    Preset(
        id=CODEX,
        name="Codex (GPT)",
        model="gpt-6.2-sol",
        vision=True,
        kind=KIND_CODEX,
        hint="platform.openai.com 申请（可选；不填就用本机 codex login 的 ChatGPT 账号）",
    ),
)

_PRESETS = {p.id: p for p in PRESETS}

# 能进 env、能进 --model 的模型名：字母数字和 . - _ / : ~ [ ] @。别的一律不收——
# 它会原样出现在子进程的 argv 里。
_MODEL_RE = re.compile(r"^[A-Za-z0-9._\-/:~\[\]@]{1,128}$")
NAME_MAX = 24


class ProviderError(ValueError):
    """接口配置不对 / 用不了。``str()`` 就是给人看的中文。"""


@dataclass(frozen=True, slots=True)
class Provider:
    """一家接口此刻的样子：出厂设置盖上用户在控制台改过的。**不含 Key**。"""

    id: str
    name: str
    kind: str
    base_url: str
    model: str
    small_model: str
    vision: bool
    configured: bool
    preset_model: str = ""
    hint: str = ""

    # Codex：本机 codex login 的状态（chatgpt / apikey / loggedin / missing / ""）。
    login: str = ""

    @property
    def needs_key(self) -> bool:
        return self.id not in (CLAUDE, CODEX)

    def view(self) -> dict:
        """给 Mac 控制台的那一行（``GET /providers``）。没有 Key，也没有 Key 的任何一截。"""
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "base_url": self.base_url,
            "model": self.model,
            "preset_model": self.preset_model,
            "vision": self.vision,
            "needs_key": self.needs_key,
            "configured": self.configured,
            "hint": self.hint,
            # 2026-11-14：Codex 那一行要显示「本机登录 ✓ / 未登录」，Key 是可选的。
            "login": self.login,
            "key_optional": self.kind == KIND_CODEX,
        }


@dataclass(frozen=True, slots=True)
class Launch:
    """一个会话这一轮该怎么起 claude：``env`` 交给 ``ClaudeAgentOptions.env``，
    ``model`` 交给 ``model=``。Claude 那条路不会走到这里（``None``）。

    ``__repr__`` 不带 env：里面有 Key，谁顺手 ``log.info(launch=...)`` 都不该漏出去。
    """

    provider: Provider
    env: dict[str, str] = field(repr=False)
    model: str


def is_known(provider_id: str | None) -> bool:
    return (provider_id or CLAUDE) in _PRESETS


def preset(provider_id: str | None) -> Preset | None:
    return _PRESETS.get(provider_id or CLAUDE)


def build_env(base_url: str, key: str, model: str, small_model: str) -> dict[str, str]:
    """第三方接口的环境变量。名字对过 claude 2.1.318 的二进制和各家文档。

    - ``ANTHROPIC_AUTH_TOKEN`` 走 ``Authorization: Bearer``，各家文档都用它；
    - ``ANTHROPIC_API_KEY`` **置空**：用户自己环境里要是有一把真的 Anthropic Key，
      不能让它跟着请求发到别人家去（OpenRouter 文档也要求显式置空）；
    - 模型别名全指到这家的模型上：CLI 内部会按 opus / sonnet / haiku / fable 别名、
      子 agent、「小快模型」去要模型，任何一个漏了都会去要一个这家没有的 claude-*；
    - ``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC``：别往 Anthropic 发遥测 / 更新检查
      （智谱文档这么配；这条线上本来也用不到）；
    - Bedrock / Vertex 的开关置空：用户环境里开着的话 base URL 会被无视。
    """
    small = small_model or model
    return {
        "ANTHROPIC_BASE_URL": base_url,
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_FABLE_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": small,
        "ANTHROPIC_SMALL_FAST_MODEL": small,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_USE_BEDROCK": "",
        "CLAUDE_CODE_USE_VERTEX": "",
    }


def check_model(raw: str) -> str:
    model = raw.strip()
    if not _MODEL_RE.match(model):
        raise ProviderError("模型名只能是字母、数字和 . - _ / : ~ [ ]，不超过 128 个字")
    return model


def check_base_url(raw: str) -> str:
    url = raw.strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ProviderError("地址要以 https:// 开头，比如 https://example.com/anthropic")
    if parsed.scheme == "http" and parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        # Key 会明文过网：只许本机的（自己起的转发代理）。
        raise ProviderError("只有本机地址（127.0.0.1）可以用 http://，别的要 https://")
    if parsed.username or parsed.password:
        raise ProviderError("地址里不要带用户名密码，Key 单独填")
    return url


# ── Key ──────────────────────────────────────────────


class KeyStore:
    """Key 从哪读。线上是钥匙串（:class:`KeychainKeys`），测试塞一个字典。"""

    def read(self, provider_id: str) -> str | None:  # pragma: no cover - 接口
        raise NotImplementedError

    def exists(self, provider_id: str) -> bool:
        return bool(self.read(provider_id))


class MemoryKeys(KeyStore):
    def __init__(self, keys: dict[str, str] | None = None) -> None:
        self.keys = dict(keys or {})
        self.reads = 0

    def read(self, provider_id: str) -> str | None:
        self.reads += 1
        return self.keys.get(provider_id) or None


class KeychainKeys(KeyStore):
    """登录钥匙串（``security find-generic-password``）。

    Mac App 存的时候 ACL 写成「信任 /usr/bin/security」（``-T /usr/bin/security``），
    所以这个常驻进程（launchd 起的 Python）读它不会弹授权框。Key 从 stdout 出来，
    不经 argv；日志里只有「读到 / 没读到」。

    ``exists`` 不带 ``-w``：只问条目在不在，不把 Key 读进内存。
    """

    def __init__(self, service: str = KEYCHAIN_SERVICE, binary: str = SECURITY_BIN) -> None:
        self._service = service
        self._binary = binary

    def _run(self, provider_id: str, *, secret: bool) -> subprocess.CompletedProcess | None:
        args = [self._binary, "find-generic-password", "-s", self._service, "-a", provider_id]
        if secret:
            args.append("-w")
        try:
            return subprocess.run(args, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("读钥匙串失败", provider=provider_id, error=exc.__class__.__name__)
            return None

    def read(self, provider_id: str) -> str | None:
        done = self._run(provider_id, secret=True)
        if done is None or done.returncode != 0:
            return None
        key = done.stdout.decode("utf-8", "replace").strip()
        return key or None

    def exists(self, provider_id: str) -> bool:
        done = self._run(provider_id, secret=False)
        return done is not None and done.returncode == 0


class WindowsCredentialKeys(KeyStore):
    """Windows 凭据管理器（:mod:`task_server.wincred`）。条目名 ``speech2agent.provider/<接口 id>``，
    和 macOS 钥匙串里的 service / account 一样。用 ``python -m task_server.keystore set provider <id>`` 存。

    读失败（不是「没有这一条」）按没有 Key 处理，日志里只记接口 id 和错误类别。
    """

    def __init__(self, service: str = KEYCHAIN_SERVICE, backend=None) -> None:
        self._service = service
        if backend is None:
            from . import wincred as backend
        self._backend = backend

    def read(self, provider_id: str) -> str | None:
        try:
            return self._backend.read(self._service, provider_id)
        except OSError as exc:
            log.warning("读凭据管理器失败", provider=provider_id, error=exc.__class__.__name__)
            return None


def system_key_store() -> KeyStore:
    """这个系统上 Key 放在哪：Windows 是凭据管理器，其余（macOS）是登录钥匙串。"""
    if os.name == "nt":
        return WindowsCredentialKeys()
    return KeychainKeys()


# ── Codex 本机登录 ───────────────────────────────────

def resolve_codex_bin(configured: str | None) -> str | None:
    """``CODEX_BIN``（不配也行）→ 绝对路径。找不到就 None（调用方说「没装 codex」）。

    2026-11-15：不再只看 PATH 和两个 Homebrew 目录，改由 :mod:`task_server.local_cli`
    自动找（PATH、Homebrew、npm 全局、nvm、volta、bun、Codex 桌面版…），结果缓存。
    """
    from .local_cli import LOCATOR

    return LOCATOR.path("codex", configured)


def parse_login_status(returncode: int, output: str) -> str | None:
    """``codex login status`` 的结果 → chatgpt / apikey / loggedin，没登录 None。

    0.160.0 实测：登录了退 0，打印 ``Logged in using ChatGPT``（API Key 登录的是
    ``Logged in using an API key``）。只认「Logged in」开头，别的一律当没登录。
    """
    text = (output or "").strip().lower()
    if returncode != 0 or "not logged in" in text or "logged in" not in text:
        return None
    if "chatgpt" in text:
        return "chatgpt"
    if "api key" in text or "api-key" in text:
        return "apikey"
    return "loggedin"


# macOS 把 codex 拦下了（2026-12-21）。Homebrew cask 装的 codex 带着隔离标记
# （com.apple.quarantine）时，头一回启动可能过不了系统的检查：进程一起来就被 SIGKILL，
# 或者干脆起不来（EPERM）。以前这两种都落进「没登录」，让人去登录——登录也一样被拦。
_MACOS = sys.platform == "darwin"
_SIGKILL = 9


def codex_blocked(returncode: int | None = None, error: BaseException | None = None) -> bool:
    """这次没跑起来，像不像是被 macOS 拦的。只在 macOS 上认：被 SIGKILL 收掉，或者 exec 报 EPERM。

    调用方只在「刚启动」这个时刻问（查登录状态、app-server 握手之前）——跑到一半被杀的不算，
    那多半是别的事（内存、用户自己杀的）。
    """
    if not _MACOS:
        return False
    if isinstance(error, OSError):
        return error.errno == errno.EPERM
    return returncode == -_SIGKILL


class CodexLogin:
    """这台 Mac 上 ``codex login`` 了没有。**只看状态，不读凭据文件**（~/.codex/auth.json 不碰）。

    ``state()``：chatgpt / apikey / loggedin = 登录了；``missing`` = 没装 codex；
    ``blocked`` = 被 macOS 拦着起不来；None = 没登录。
    """

    def __init__(self, codex_bin: str | None = "codex", *, clock: Callable[[], float] = time.monotonic) -> None:
        self._bin = codex_bin
        self._clock = clock
        self._cached: tuple[str | None, float] | None = None

    def state(self) -> str | None:
        now = self._clock()
        if self._cached is not None and self._cached[1] > now:
            return self._cached[0]
        value = self._probe()
        self._cached = (value, now + CODEX_LOGIN_TTL)
        return value

    @property
    def binary(self) -> str | None:
        return self._bin

    def forget(self) -> None:
        self._cached = None

    def _probe(self) -> str | None:
        binary = resolve_codex_bin(self._bin)
        if binary is None:
            return "missing"
        from .local_cli import cli_env, refuse_batch

        try:
            refuse_batch(binary)
            done = subprocess.run(
                [binary, "login", "status"], capture_output=True, timeout=10, check=False,
                stdin=subprocess.DEVNULL,
                # npm / nvm 装的 codex 是 node 脚本：PATH 里要有它旁边的 node。
                env=cli_env(binary),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("查 codex 登录状态失败", error=exc.__class__.__name__)
            return "blocked" if codex_blocked(error=exc) else None
        if codex_blocked(done.returncode):
            log.warning("codex 一启动就被系统收掉了，多半是 macOS 拦的")
            return "blocked"
        # 状态那句有的版本打在 stderr 上：两路都看。只取结论，原文不进日志。
        output = (done.stdout + b"\n" + done.stderr).decode("utf-8", "replace")
        return parse_login_status(done.returncode, output)


def codex_logged_in(state: str | None) -> bool:
    return state not in (None, "missing", "blocked")


CODEX_NOT_LOGGED_IN = (
    "Codex 还没登录：在 Mac 控制台「…」›「AI 接口」里点 Codex 那一行的「连接」（等于在终端运行 codex login，用 ChatGPT 账号），"
    "或者给 Codex 填一把 OpenAI API Key"
)
CODEX_MISSING = (
    "这台 Mac 上找不到 codex 命令行：先装 Codex CLI（npm install -g @openai/codex），"
    "装好后在 Mac 控制台「…」›「AI 接口」里点「重新检测」"
)
# 以 "Codex " 开头：describe_failure 认这个开头，不再套一层「Codex 出错了：」。
CODEX_BLOCKED = (
    "Codex 被 macOS 拦住了，没能启动：在这台 Mac 的终端里运行一次 codex，"
    "系统问的时候到「系统设置」›「隐私与安全性」里允许它，然后再试一次"
)
CODEX_BLOCKED_EN = (
    "Codex was blocked by macOS before it could start. Run codex once in Terminal on your Mac, "
    "allow it under System Settings, Privacy & Security if macOS asks, then try again."
)


def codex_blocked_text(lang: str = LANG_ZH) -> str:
    return CODEX_BLOCKED_EN if is_en(lang) else CODEX_BLOCKED


if os.name == "nt":
    # Windows（2026-12-12）：没装，或者装的是一个解不开的 .cmd 垫片（批处理我们不执行，见 winshim）。
    # 两种情况同一个办法：装 / 升级到最新的 npm 包，它带原生的 codex.exe。
    CODEX_MISSING = (
        "这台电脑上找不到能用的 codex 命令行：在 PowerShell 里运行 npm install -g @openai/codex"
        "（已经装过也再运行一次，升级到最新），然后在 Ahoy 窗口的 Agent 一栏点「重新检查」"
    )
    # Windows 上没有「AI 接口」那一页，登录就是在 PowerShell 里敲 codex login。
    CODEX_NOT_LOGGED_IN = (
        "Codex 还没登录：在这台电脑的 PowerShell 里运行 codex login（用 ChatGPT 账号），"
        "然后在 Ahoy 窗口的 Agent 一栏点「重新检查」"
    )


# ── 配置 ─────────────────────────────────────────────


class ProviderRegistry:
    """所有接口的配置：出厂预设 + ``providers.json`` 里用户改过的 + 钥匙串里有没有 Key。

    ``providers.json`` 的形状（只有非机密）::

        {"default": "deepseek",
         "providers": {"deepseek": {"model": "deepseek-v4-pro"},
                       "custom": {"name": "公司网关", "base_url": "https://…", "model": "…", "vision": false}}}
    """

    def __init__(
        self,
        state_file: Path | None = None,
        keys: KeyStore | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        codex_login: CodexLogin | None = None,
        local: LocalAgents | None = None,
    ) -> None:
        self._state_file = state_file
        # 2026-11-15：Claude / Codex 本机命令行在哪、登没登、「连接」（local_cli.LocalAgents）。
        # 不给 = 控制台那两行不带 local（测试、老的接线）。
        self.local = local
        # 装着的 codex 是哪一版（测试换成假的）。None = 去问本机命令行（没接 local 就当不知道）。
        self.codex_version: Callable[[], str] | None = None
        self._keys = keys or system_key_store()
        # 不给 = 当 Codex 没登录（测试、老的接线）。线上 __main__ 给一个真的。
        self._codex_login = codex_login
        self._clock = clock
        self._default = CLAUDE
        self._overrides: dict[str, dict] = {}
        self._presence: dict[str, tuple[bool, float]] = {}
        self._load()

    # ── 读 ──

    @property
    def default_id(self) -> str:
        """新会话默认用哪家。设的那家后来 Key 被删了，就退回 Claude。"""
        if self._default != CLAUDE and not self.get(self._default).configured:
            return CLAUDE
        return self._default

    def name_of(self, provider_id: str | None) -> str:
        """会话列表上那个名字。不起进程、不碰钥匙串（每次推会话事件都要问）。"""
        pid = provider_id or CLAUDE
        p = _PRESETS.get(pid)
        if p is None:
            return pid
        if pid == CUSTOM:
            return self._overrides.get(CUSTOM, {}).get("name") or p.name
        return p.name

    def vision_of(self, provider_id: str | None) -> bool:
        pid = provider_id or CLAUDE
        p = _PRESETS.get(pid)
        if p is None:
            return False
        override = self._overrides.get(pid, {}).get("vision")
        return bool(override) if isinstance(override, bool) else p.vision

    def model_of(self, provider_id: str | None) -> str:
        """这家此刻配的默认模型名。不起进程、不碰钥匙串（每次推会话事件都要问，2026-11-14）。
        Claude 返回空串：它的默认是任务服务的 TASK_MODEL，由执行器补。"""
        pid = provider_id or CLAUDE
        p = _PRESETS.get(pid)
        if p is None or pid == CLAUDE:
            return ""
        return self._overrides.get(pid, {}).get("model") or self.default_model_of(pid)

    def _codex_cli_version(self) -> str:
        if self.codex_version is not None:
            return self.codex_version()
        if self.local is None:
            return ""  # 没接本机命令行（测试、老接线）：不去找、不起进程，当不知道
        try:
            from .local_cli import LOCATOR

            found = LOCATOR.find("codex", self.codex_bin)  # 有缓存：每次推会话事件都会问到这里
        except Exception:
            return ""
        return found.version if found else ""

    def default_model_of(self, provider_id: str) -> str:
        """这家**没存过模型**时用哪个。Codex：出厂默认要是装着的 CLI 跑不了，退到它跑得了的那个。"""
        p = _PRESETS[provider_id]
        if p.kind != KIND_CODEX:
            return p.model
        from .models import codex_default_for  # 晚导入：models 要用这个模块

        return codex_default_for(self._codex_cli_version(), p.model)

    def get(self, provider_id: str | None) -> Provider:
        pid = provider_id or CLAUDE
        p = _PRESETS.get(pid)
        if p is None:
            raise ProviderError(f"没有叫 {pid} 的 AI 接口")
        o = self._overrides.get(pid, {})
        base_url = o.get("base_url") or p.base_url
        default_model = self.default_model_of(pid)
        model = o.get("model") or default_model
        small = p.small_model if model == default_model else ""
        login = ""
        if pid == CLAUDE:
            configured = True
        elif p.kind == KIND_CODEX:
            # 本机登录了、或者钥匙串里有 Key，都算能用。
            login = self.codex_login_state() or ""
            configured = bool(model) and (codex_logged_in(login or None) or self._has_key(pid))
        elif not base_url or not model:
            configured = False
        else:
            configured = self._has_key(pid)
        return Provider(
            id=pid,
            name=self.name_of(pid),
            kind=p.kind,
            base_url=base_url,
            model=model,
            # 用户改了模型名：小模型跟着用同一个（出厂那个小模型未必和新模型同一家族）。
            small_model=small or model,
            vision=self.vision_of(pid),
            configured=configured,
            preset_model=default_model,
            hint=p.hint,
            login=login,
        )

    @property
    def codex_bin(self) -> str:
        return (self._codex_login.binary if self._codex_login is not None else None) or "codex"

    def codex_login_state(self) -> str | None:
        if self._codex_login is None:
            return None
        return self._codex_login.state()

    def kind_of(self, provider_id: str | None) -> str:
        """这家接口是哪种 agent。不起进程、不碰钥匙串。"""
        p = _PRESETS.get(provider_id or CLAUDE)
        return p.kind if p is not None else KIND_CLAUDE_CODE

    def all(self) -> list[Provider]:
        return [self.get(p.id) for p in PRESETS]

    def available(self) -> list[Provider]:
        """新建会话页能选的：填好了的。Claude 永远在。"""
        return [p for p in self.all() if p.configured]

    def launch(self, provider_id: str | None, model: str | None = None) -> Launch | None:
        """这个会话这一轮怎么起 claude。Claude（含老会话）→ ``None`` = 一切照旧。

        Key 在这一刻才读（每轮读一次，不缓存）：用户在控制台换了 Key，下一轮就用新的。

        ``model``（2026-11-14，选模型和强度）：会话里选的模型，盖过这家配的默认。主模型和
        opus / sonnet / fable 别名、子 agent 跟着换；**小模型那一档不跟**（起标题、haiku 别名
        还用这家配的小模型）——选了个贵的大模型，不该连起标题都用它，也不该让 CLI 去要一个
        这家没有的 claude-haiku。返回的 ``provider.model`` 就是这一轮实际用的，出错时
        :func:`describe_failure` 说的是它。
        """
        pid = provider_id or CLAUDE
        if pid == CLAUDE:
            return None
        provider = self.get(pid)
        if model:
            provider = replace(provider, model=check_model(model))
        if provider.kind == KIND_CODEX:
            return self._codex_launch(provider)
        if provider.kind != KIND_CLAUDE_CODE:
            raise ProviderError(f"{provider.name} 这种接口还不支持")
        if not provider.base_url:
            raise ProviderError(f"{provider.name} 还没填地址：在 Mac 控制台「…」›「AI 接口」里填")
        key = self._keys.read(pid)
        if not key:
            self._presence.pop(pid, None)
            raise ProviderError(f"{provider.name} 的 Key 没填：在 Mac 控制台「…」›「AI 接口」里填")
        env = build_env(provider.base_url, key, provider.model, provider.small_model)
        return Launch(provider=replace(provider, configured=True), env=env, model=provider.model)

    def _codex_launch(self, provider: Provider) -> Launch:
        """Codex 这一轮怎么起：有 Key 就用 Key（经 env 交给 codex 子进程），没有就用本机登录。"""
        if self._codex_login is not None:
            self._codex_login.forget()  # 每轮现查一次：用户可能刚在终端里登录 / 登出
        login = self.codex_login_state()
        if login == "missing":
            raise ProviderError(CODEX_MISSING)
        if login == "blocked":
            raise ProviderError(CODEX_BLOCKED)  # 有没有 Key 都一样：程序本身起不来
        key = self._keys.read(provider.id)
        if key:
            env = {CODEX_KEY_ENV: key}
        elif codex_logged_in(login):
            env = {}
        else:
            self._presence.pop(provider.id, None)
            raise ProviderError(CODEX_NOT_LOGGED_IN)
        return Launch(
            provider=replace(provider, configured=True, login=login or ""),
            env=env,
            model=provider.model,
        )

    # ── 写 ──

    def update(
        self,
        provider_id: str,
        *,
        model: str | None = None,
        base_url: str | None = None,
        name: str | None = None,
        vision: bool | None = None,
    ) -> Provider:
        p = _PRESETS.get(provider_id)
        if p is None:
            raise ProviderError(f"没有叫 {provider_id} 的 AI 接口")
        if provider_id == CLAUDE and (model or base_url):
            raise ProviderError("Claude 走本机登录，模型跟着任务服务的 TASK_MODEL")
        o = dict(self._overrides.get(provider_id, {}))
        if model is not None:
            m = model.strip()
            if not m or m == p.model:
                o.pop("model", None)
            else:
                o["model"] = check_model(m)
        if base_url is not None:
            if provider_id != CUSTOM:
                raise ProviderError("只有「自定义」能改地址")
            o["base_url"] = check_base_url(base_url) if base_url.strip() else ""
        if name is not None:
            if provider_id != CUSTOM:
                raise ProviderError("只有「自定义」能改名字")
            o["name"] = name.strip()[:NAME_MAX]
        if vision is not None:
            if provider_id != CUSTOM:
                raise ProviderError("只有「自定义」能改看不看图")
            o["vision"] = bool(vision)
        if o:
            self._overrides[provider_id] = o
        else:
            self._overrides.pop(provider_id, None)
        # 控制台存完 Key 会紧跟着来一发 PUT：顺手把「有没有 Key」的缓存清掉。
        self._presence.pop(provider_id, None)
        if provider_id == CODEX and self._codex_login is not None:
            self._codex_login.forget()
        self._save()
        log.info("改了 AI 接口的配置", provider=provider_id, fields=sorted(o))
        return self.get(provider_id)

    def set_default(self, provider_id: str) -> str:
        provider = self.get(provider_id)
        if not provider.configured:
            raise ProviderError(f"{provider.name} 还没填好，不能设成默认")
        self._default = provider_id
        self._save()
        log.info("新会话默认的 AI 接口", provider=provider_id)
        return provider_id

    def forget_key_cache(self, provider_id: str | None = None) -> None:
        if provider_id is None:
            self._presence.clear()
        else:
            self._presence.pop(provider_id, None)
        if provider_id in (None, CODEX) and self._codex_login is not None:
            self._codex_login.forget()

    def resolve_for_new_session(self, requested: str | None) -> str | None:
        """新会话钉哪家。没指定 → 默认那家。返回 ``None`` = Claude（库里存 NULL，和老会话一样）。"""
        pid = (requested or "").strip() or self.default_id
        provider = self.get(pid)
        if not provider.configured:
            if provider.kind == KIND_CODEX:
                if provider.login == "blocked":
                    raise ProviderError(CODEX_BLOCKED)
                raise ProviderError(CODEX_MISSING if provider.login == "missing" else CODEX_NOT_LOGGED_IN)
            raise ProviderError(f"{provider.name} 还没填好 Key，先在 Mac 控制台「…」›「AI 接口」里填")
        return None if pid == CLAUDE else pid

    # ── 内部 ──

    def _has_key(self, provider_id: str) -> bool:
        now = self._clock()
        cached = self._presence.get(provider_id)
        if cached is not None and cached[1] > now:
            return cached[0]
        present = self._keys.exists(provider_id)
        self._presence[provider_id] = (present, now + KEY_PRESENCE_TTL)
        return present

    def _load(self) -> None:
        if self._state_file is None or not self._state_file.exists():
            return
        try:
            data = json.loads(self._state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("读 AI 接口配置失败，按出厂设置", error=str(exc))
            return
        if not isinstance(data, dict):
            return
        default = data.get("default")
        if isinstance(default, str) and default in _PRESETS:
            self._default = default
        raw = data.get("providers")
        if isinstance(raw, dict):
            for pid, fields in raw.items():
                if pid in _PRESETS and isinstance(fields, dict):
                    self._overrides[pid] = {
                        k: v for k, v in fields.items()
                        if k in ("model", "base_url", "name", "vision")
                    }

    def _save(self) -> None:
        if self._state_file is None:
            return
        data = {"default": self._default, "providers": self._overrides}
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_file)
        except OSError as exc:
            log.warning("保存 AI 接口配置失败，重启后会丢", error=str(exc))


# ── 出错时说人话 ─────────────────────────────────────

_FAILURE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"401|unauthori[sz]ed|authentication|invalid[ _-]?(api[ _-]?)?key|incorrect api key", re.I),
     "Key 不对或者已经失效"),
    (re.compile(r"402|insufficient|balance|quota|余额|欠费|credit", re.I),
     "余额不足或额度用完了"),
    (re.compile(r"403|forbidden|permission denied", re.I), "这把 Key 没有权限用这个模型"),
    # 「issue with the selected model (X). It may not exist」是 claude CLI 自己的说法（2.1.325）。
    (re.compile(r"model[^\n]{0,40}(not[ _]?found|not exist|does not exist|invalid|unknown|not supported)"
                r"|(unknown|invalid|unsupported)[ _]model|issue with the selected model|404", re.I),
     "它不认这个模型名"),
    (re.compile(r"429|rate[ _-]?limit|too many requests|overloaded|529", re.I),
     "请求太多被限流了，过一会儿再试"),
    (re.compile(r"timed? ?out|timeout|超时", re.I), "请求超时了"),
    (re.compile(r"connect|connection|ENOTFOUND|getaddrinfo|ECONNREFUSED|network|dns", re.I),
     "连不上它的服务器"),
    (re.compile(r"5\d\d|internal server error|bad gateway|service unavailable", re.I),
     "它的服务器出错了"),
)


# Codex 的报错（2026-11-14）：codex_runner 把 turn.error 拼成「原文（codexErrorInfo）」，
# 这里先按 codexErrorInfo / OpenAI 的错误码认，认不出来再走上面那套通用的。
_CODEX_FAILURE_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"unauthori[sz]ed|401|not logged in|login|token (has )?expired|refresh token", re.I),
     "登录失效了：在 Mac 控制台「…」›「AI 接口」里点 Codex 的「连接」重新登录（或在终端运行 codex login）"),
    (re.compile(r"usageLimitExceeded|usage limit|sessionBudgetExceeded|insufficient_quota|quota", re.I),
     "用量到上限了（ChatGPT 套餐的 Codex 额度用完了），等额度重置再试"),
    (re.compile(r"rateLimitExceeded|rate[ _-]?limit|429|too many requests", re.I),
     "请求太多被限流了，过一会儿再试"),
    (re.compile(r"model_not_found|model[^\n]{0,60}(not supported|not found|does not exist)", re.I),
     "它不认这个模型名"),
    (re.compile(r"contextWindowExceeded|context window|context_length", re.I),
     "这段对话太长，超出上下文了：开个新会话再说"),
    (re.compile(r"serverOverloaded|overloaded|internalServerError|5\d\d", re.I),
     "OpenAI 的服务器忙或出错了，过一会儿再试"),
    (re.compile(r"httpConnectionFailed|responseStream|connection|network|dns", re.I),
     "连不上 OpenAI 的服务器"),
    (re.compile(r"sandboxError|sandbox", re.I), "Codex 的沙箱出错了"),
)


def explain_codex_failure(raw: str) -> str | None:
    for pattern, reason in _CODEX_FAILURE_RULES:
        if pattern.search(raw or ""):
            return reason
    return explain_failure(raw)


def explain_failure(raw: str) -> str | None:
    """一段英文报错 → 一句中文原因。认不出来就是 None（调用方原样附上原文）。"""
    for pattern, reason in _FAILURE_RULES:
        if pattern.search(raw or ""):
            return reason
    return None


# 上面两张表里那些原因的英文（2026-11-28，英文支持）。键就是中文原文：两张表加一条
# 原因时这里漏了，``test_every_failure_reason_has_english`` 就红。
_REASON_EN: dict[str, str] = {
    "Key 不对或者已经失效": "the key is wrong or has expired",
    "余额不足或额度用完了": "the account is out of credit or quota",
    "这把 Key 没有权限用这个模型": "this key isn't allowed to use that model",
    "它不认这个模型名": "it doesn't recognize that model name",
    "请求太多被限流了，过一会儿再试": "too many requests were sent; try again in a moment",
    "请求超时了": "the request timed out",
    "连不上它的服务器": "its servers can't be reached",
    "它的服务器出错了": "its servers returned an error",
    "登录失效了：在 Mac 控制台「…」›「AI 接口」里点 Codex 的「连接」重新登录（或在终端运行 codex login）":
        "the sign-in has expired; open AI Providers in the Mac console and click Connect for Codex, "
        "or run codex login in a terminal",
    "用量到上限了（ChatGPT 套餐的 Codex 额度用完了），等额度重置再试":
        "the Codex usage limit of the ChatGPT plan is reached; try again after it resets",
    "这段对话太长，超出上下文了：开个新会话再说": "this conversation has become too long for the model; start a new session",
    "OpenAI 的服务器忙或出错了，过一会儿再试": "OpenAI's servers are busy or returned an error; try again in a moment",
    "连不上 OpenAI 的服务器": "OpenAI's servers can't be reached",
    "Codex 的沙箱出错了": "Codex's sandbox failed",
}

# 在 Windows 上换个说法的那一条（没有「AI 接口」那一页）。
_REASON_EN_WINDOWS: dict[str, str] = {
    "登录失效了：在 Mac 控制台「…」›「AI 接口」里点 Codex 的「连接」重新登录（或在终端运行 codex login）":
        "the sign-in has expired; run codex login in PowerShell on the computer",
}


# 起不来的那几句（``ProviderRegistry.launch``）的英文（2026-11-28）。它们会进播报稿
# （「任务没能完成。DeepSeek 的 Key 没填……」），所以英文任务得换。Mac 控制台上「AI 接口」
# 那一页的配置报错不在这里：那一页只在 Mac App 里，照旧中文。
_LAUNCH_EN: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^没有叫 (?P<x>.+) 的 AI 接口$"), "There's no AI provider called {x}."),
    (re.compile(r"^(?P<x>.+) 这种接口还不支持$"), "{x} isn't supported yet."),
    (re.compile(r"^(?P<x>.+) 还没填地址："), "{x} has no address yet. Enter one under AI Providers in the Mac console."),
    (re.compile(r"^(?P<x>.+) 的 Key 没填："), "{x} has no key yet. Enter one under AI Providers in the Mac console."),
    (re.compile(r"^Codex 被 macOS 拦住了"), CODEX_BLOCKED_EN),
    (re.compile(r"^Codex 还没登录：在这台电脑的 PowerShell"), "Codex isn't signed in. On the computer, run codex login in PowerShell "
     "and sign in with a ChatGPT account, then press Check Again under Agent in the Ahoy window."),
    (re.compile(r"^Codex 还没登录"), "Codex isn't signed in. Open AI Providers in the Mac console and click Connect "
     "on the Codex row, or enter an OpenAI API key for Codex."),
    (re.compile(r"^这台 Mac 上找不到 codex 命令行"), "Codex isn't installed on this Mac. Install the Codex CLI, "
     "then open AI Providers in the Mac console and click Check Again."),
    (re.compile(r"^这台电脑上找不到能用的 codex 命令行"), "Ahoy can't find Codex on this computer. Open the Ahoy window "
     "on the computer: the Agent section shows how to install or update it. Then press Check Again."),
)


def localize_provider_error(message: str, lang: str = LANG_ZH) -> str:
    """``ProviderError`` 的中文 → 这个任务的语言。中文任务、认不出来的原样给。"""
    if not is_en(lang):
        return message
    for pattern, english in _LAUNCH_EN:
        match = pattern.search(message)
        if match:
            fields = {k: localize_name(v, lang) for k, v in match.groupdict().items()}
            return for_this_computer(english, lang).format(**fields)
    return message


def failure_reason_en(reason: str) -> str:
    """中文原因 → 英文。没收录的（不该有）原样给。"""
    if _i18n.WINDOWS and reason in _REASON_EN_WINDOWS:
        return _REASON_EN_WINDOWS[reason]
    return for_this_computer(_REASON_EN.get(reason, reason), "en")


def describe_failure(provider: Provider, raw: str, lang: str = LANG_ZH) -> str:
    """任务失败时给人看 / 念的那句：哪家、为什么。``lang``（2026-11-28）：en 说英文。"""
    if provider.kind == KIND_CODEX:
        text = (raw or "").strip()
        # codex_runner / launch 自己写好的中文（没登录、没装 CLI）不再套一层。
        if text.startswith(("Codex ", "这台 Mac 上找不到 codex", "这台电脑上找不到能用的 codex")):
            return text
        reason = explain_codex_failure(text)
        shown = (text or t("no_more_info", lang))[:200]
    else:
        reason = explain_failure(raw)
        shown = (raw or t("no_more_info", lang)).strip()[:200]
    if reason is None:
        return t("provider_failed", lang, name=localize_name(provider.name, lang), reason=shown)
    if reason == "它不认这个模型名":
        reason = t("provider_bad_model", lang, model=provider.model)
    elif is_en(lang):
        reason = failure_reason_en(reason)
    return t("provider_failed", lang, name=localize_name(provider.name, lang), reason=reason)


# ── 测试一下 ─────────────────────────────────────────

TEST_TIMEOUT_SECONDS = 20.0


async def probe(registry: ProviderRegistry, provider_id: str, *, transport=None) -> tuple[bool, str]:
    """[测试] 按钮：真发一个最小的请求（``max_tokens=1``），回 (通没通, 一句中文)。

    走 Anthropic 的 ``POST {base}/v1/messages``——和 claude CLI 用的是同一个口子，
    这里通了 CLI 基本就通。Claude 本机登录那一行不测（它要的是 OAuth，不是 Key）。
    """
    import httpx

    if provider_id == CLAUDE:
        # 2026-11-15：有 local 的话顺手看一眼登没登（claude auth status，不花额度）。
        local = registry.local
        if local is not None:
            local.claude_auth.forget()
            status = await asyncio.to_thread(local.status, CLAUDE)
            if status.state == "missing":
                return False, "这台 Mac 上找不到 claude 命令行"
            if status.state == "logged_out":
                return False, "Claude 还没登录：点「连接」"
            if status.state == "connected":
                return True, f"通：本机登录（{status.account}）" if status.account else "通：本机登录"
        return True, "Claude 走本机登录，不用测"
    if registry.kind_of(provider_id) == KIND_CODEX:
        from .codex_runner import probe_codex

        try:
            launch = await asyncio.to_thread(registry.launch, provider_id)
        except ProviderError as exc:
            return False, str(exc)
        assert launch is not None
        return await probe_codex(launch, codex_bin=registry.codex_bin)
    try:
        # 读钥匙串要起一个 security 进程，别卡事件循环。
        launch = await asyncio.to_thread(registry.launch, provider_id)
    except ProviderError as exc:
        return False, str(exc)
    assert launch is not None
    provider = launch.provider
    headers = {
        "authorization": f"Bearer {launch.env['ANTHROPIC_AUTH_TOKEN']}",
        # 有的家只认 x-api-key（Anthropic 自己的头）。两个都带，CLI 的 AUTH_TOKEN 走的是前者。
        "x-api-key": launch.env["ANTHROPIC_AUTH_TOKEN"],
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    body = {
        "model": provider.model.split("[", 1)[0],
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ping"}],
    }
    url = f"{provider.base_url.rstrip('/')}/v1/messages"
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=TEST_TIMEOUT_SECONDS, transport=transport) as http:
            response = await http.post(url, headers=headers, json=body)
    except httpx.TimeoutException:
        return False, f"不通：{TEST_TIMEOUT_SECONDS:.0f} 秒没回应"
    except httpx.HTTPError as exc:
        log.info("测试 AI 接口：连不上", provider=provider_id, error=exc.__class__.__name__)
        return False, f"不通：连不上 {urlparse(url).hostname}"
    ms = int((time.monotonic() - started) * 1000)
    if response.status_code < 400:
        log.info("测试 AI 接口：通", provider=provider_id, ms=ms)
        return True, f"通（{ms} 毫秒，模型 {provider.model}）"
    text = response.text[:400]
    reason = explain_failure(f"{response.status_code} {text}") or f"HTTP {response.status_code}"
    if reason == "它不认这个模型名":
        reason = f"它不认模型名 {provider.model}"
    log.info("测试 AI 接口：不通", provider=provider_id, status=response.status_code)
    return False, f"不通：{reason}"


__all__ = [
    "CLAUDE",
    "CODEX",
    "CODEX_KEY_ENV",
    "CUSTOM",
    "CodexLogin",
    "KEYCHAIN_SERVICE",
    "KIND_CLAUDE_CODE",
    "KIND_CODEX",
    "KeyStore",
    "KeychainKeys",
    "Launch",
    "MemoryKeys",
    "WindowsCredentialKeys",
    "system_key_store",
    "PRESETS",
    "Provider",
    "ProviderError",
    "ProviderRegistry",
    "build_env",
    "describe_failure",
    "explain_codex_failure",
    "explain_failure",
    "parse_login_status",
    "resolve_codex_bin",
    "probe",
]
