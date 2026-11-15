# SPDX-License-Identifier: AGPL-3.0-only
"""选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）。

会话钉的是**哪家**（provider，建的时候定、不改）；**哪个模型、多大强度**可以在会话里改，
下一句起生效。这里管三件事：

1. **每家有哪些模型**：能在线拿就在线拿（缓存 10 分钟），拿不到用内置的；列表最后
   App 永远加一项「自定义…」让用户自己敲。来源对过官方文档 / CLI（2026-11-14）：

   - Codex：``codex app-server`` 的 ``model/list``（0.160.0），每个模型自带
     ``supportedReasoningEfforts`` 和 ``defaultReasoningEffort``；
   - Claude（本机登录）：没有能用 OAuth 问的列表，内置别名 + Claude 5 家族全名
     （claude 2.1.325 的二进制里都有）；
   - DeepSeek：``GET https://api.deepseek.com/models``（api-docs.deepseek.com/api/list-models），
     每个模型带 ``effort.supported_levels`` / ``default_level``；
   - Kimi：``GET https://api.moonshot.cn/v1/models``（platform.kimi.com/docs/api/list-models），
     带 ``supports_image_in``；
   - OpenRouter：``GET https://openrouter.ai/api/v1/models?supported_parameters=tools``
     （要 Key），只留能调工具的；
   - 自定义 / 智谱 / MiniMax：试一下 Anthropic 那种 ``GET {base}/v1/models``，不通就内置；
   - 千问：百炼文档明说 Anthropic 兼容口没有列模型的接口（/v1/models 404），只用内置。

2. **每家认不认强度、认哪几档**：

   - Claude、以及走 Claude Code 的几家：强度经 CLI 的 ``--effort``（→ API 的
     ``output_config.effort``）。DeepSeek 文档写了 ``output_config`` 只认 effort；
     Kimi / MiniMax 文档让配 ``CLAUDE_CODE_EFFORT_LEVEL``；智谱文档说 low/medium/high
     都当 high、xhigh/max 当 max（所以只给「高 / 最高」两档）；
   - 千问、OpenRouter、自定义：文档没说认不认，**不给强度**（App 那一栏不出来）；
   - Codex：``turn/start.effort``，档位按模型（model/list 给的）。

3. **会话上那颗胶囊显示什么**：:func:`session_model_view`（不起进程、不碰钥匙串）。

Key 只在这里读一次拿列表用，不进日志、不进缓存。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import structlog

from .providers import (
    CLAUDE,
    CODEX,
    CUSTOM,
    KIND_CODEX,
    Launch,
    ProviderError,
    ProviderRegistry,
    check_model,
    is_known,
)

log = structlog.get_logger(__name__)

# 在线拿到的列表缓存多久。新建会话页、会话页胶囊每次点开都要问。
CACHE_TTL = 600.0
# 拿不到时多久之后再试（别每次点开都等一次超时）。
FAIL_TTL = 60.0
FETCH_TIMEOUT = 10.0
# 一家最多给 App 多少个（OpenRouter 能调工具的有几百个）。
MAX_MODELS = 120

# ── 强度 ─────────────────────────────────────────────

# 中文名。顺序就是从低到高。Codex 0.160.0 的 model/list 实测有 low…max、ultra；
# minimal / none 是老版本 / 别的模型可能报的，先备着。
EFFORT_LABELS: dict[str, str] = {
    "none": "不思考",
    "minimal": "最低",
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "极高",
    "max": "最高",
    "ultra": "超高",
}
_EFFORT_ORDER = {name: i for i, name in enumerate(EFFORT_LABELS)}
_EFFORT_RE = re.compile(r"^[a-z]{1,16}$")

# claude CLI 的 --effort 认的（2.1.325 帮助：low, medium, high, xhigh, max）。
CLAUDE_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


def effort_label(effort: str | None) -> str:
    if not effort:
        return ""
    return EFFORT_LABELS.get(effort, effort)


def sort_efforts(efforts) -> tuple[str, ...]:
    seen: list[str] = []
    for e in efforts:
        if isinstance(e, str) and _EFFORT_RE.match(e) and e not in seen:
            seen.append(e)
    return tuple(sorted(seen, key=lambda e: _EFFORT_ORDER.get(e, len(_EFFORT_ORDER))))


@dataclass(frozen=True, slots=True)
class EffortSupport:
    """一家接口对「强度」的态度。``levels`` 空 = 没这回事（App 不显示那一栏）。

    ``default``：不选时那家实际用哪档（文档写了的才填；None = 不知道，App 显示「默认」）。
    ``per_model``：档位按模型给（Codex、DeepSeek 在线列表），这里的只是兜底。
    """

    levels: tuple[str, ...] = ()
    default: str | None = None
    per_model: bool = False


EFFORTS: dict[str, EffortSupport] = {
    # Claude Code 自己的默认档随模型变（Opus 5.5 的 API 默认是 medium），不替它说。
    CLAUDE: EffortSupport(CLAUDE_EFFORTS),
    # api-docs.deepseek.com/api/list-models 示例：["low", "high", "max"]，默认 high。
    "deepseek": EffortSupport(("low", "high", "max"), "high", per_model=True),
    # platform.kimi.com/docs/guide/claude-code-kimi：K3 一直在推理，推荐 max。
    # 文档没列别的档；xhigh 有的 CLI 版本会降成 high，不给。
    "kimi": EffortSupport(("low", "medium", "high", "max"), "max"),
    # docs.bigmodel.cn/cn/guide/develop/claude：low/medium/high → high，xhigh/max → max。
    "glm": EffortSupport(("high", "max"), "high"),
    # platform.minimax.cn/docs/token-plan/claude-code：low…max 五档，不设时 Claude Code 用 high。
    "minimax": EffortSupport(CLAUDE_EFFORTS, "high"),
    # 千问 / OpenRouter / 自定义：文档没说，不给。
    "qwen": EffortSupport(),
    "openrouter": EffortSupport(),
    CUSTOM: EffortSupport(),
    CODEX: EffortSupport(("low", "medium", "high", "xhigh", "max"), None, per_model=True),
}


def effort_support(provider_id: str | None) -> EffortSupport:
    return EFFORTS.get(provider_id or CLAUDE, EffortSupport())


# ── 模型 ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ModelOption:
    id: str
    name: str = ""
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    vision: bool | None = None

    def view(self) -> dict[str, Any]:
        row: dict[str, Any] = {
            "id": self.id,
            "name": self.name or self.id,
            "efforts": [{"id": e, "label": effort_label(e)} for e in self.efforts],
            "default_effort": self.default_effort,
        }
        if self.vision is not None:
            row["vision"] = self.vision
        return row


def _same(provider_id: str, *rows: tuple) -> tuple[ModelOption, ...]:
    """内置列表：档位都用这家的那套。"""
    support = effort_support(provider_id)
    return tuple(
        ModelOption(id=r[0], name=r[1], efforts=support.levels, default_effort=support.default,
                    vision=r[2] if len(r) > 2 else None)
        for r in rows
    )


_CODEX_ALL = ("low", "medium", "high", "xhigh", "max", "ultra")
_CODEX_NO_ULTRA = ("low", "medium", "high", "xhigh", "max")

# 内置列表（2026-11-14 对过）。第一项不一定是默认：默认是控制台配的那个，见 list_models。
BUILTIN: dict[str, tuple[ModelOption, ...]] = {
    # claude 2.1.325：--model 收别名（fable / opus / sonnet / haiku）或全名。
    CLAUDE: _same(
        CLAUDE,
        ("opus", "Opus（最新）"),
        ("sonnet", "Sonnet（最新）"),
        ("haiku", "Haiku（最新）"),
        ("fable", "Fable（最新）"),
        ("claude-opus-5-5", "Claude Opus 5.5"),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
        ("claude-haiku-5-5", "Claude Haiku 5.5"),
        ("claude-fable-5-1", "Claude Fable 5.1"),
    ),
    # api-docs.deepseek.com/guides/anthropic_api：flash 收图，v4-pro 不收。
    "deepseek": _same(
        "deepseek",
        ("deepseek-flash[1m]", "DeepSeek Flash（1M 上下文）", True),
        ("deepseek-v4-pro", "DeepSeek V4 Pro", False),
    ),
    "kimi": _same(
        "kimi",
        ("kimi-k3[1m]", "Kimi K3（1M 上下文）", True),
        ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
    ),
    "glm": _same(
        "glm",
        ("glm-5.2", "GLM-5.2"),
        ("glm-5.2[1m]", "GLM-5.2（1M 上下文）"),
        ("glm-4.7", "GLM-4.7"),
    ),
    # help.aliyun.com/zh/model-studio/claude-code 里出现过的（按量付费 / Coding Plan）。
    "qwen": _same(
        "qwen",
        ("qwen3.7-max", "Qwen3.7 Max"),
        ("qwen3.8-max", "Qwen3.8 Max"),
        ("qwen3.7-plus", "Qwen3.7 Plus"),
        ("qwen3.8-flash", "Qwen3.8 Flash"),
        ("qwen3.6-flash", "Qwen3.6 Flash"),
    ),
    "minimax": _same(
        "minimax",
        ("MiniMax-M3.1-Flash[1m]", "MiniMax M3.1 Flash（1M 上下文）"),
        ("MiniMax-M3.1-Flash", "MiniMax M3.1 Flash"),
    ),
    "openrouter": _same(
        "openrouter",
        ("~anthropic/claude-sonnet-latest", "Claude Sonnet（最新，经 OpenRouter）", True),
        ("~anthropic/claude-haiku-latest", "Claude Haiku（最新，经 OpenRouter）", True),
    ),
    CUSTOM: (),
    # codex 0.160.0 的 model/list 实测（ChatGPT 账号）。在线拿不到时用。
    CODEX: (
        ModelOption("gpt-6.1-sol", "GPT-6.1-Sol", _CODEX_ALL, "low", True),
        ModelOption("gpt-6-astra", "GPT-6-Astra", _CODEX_ALL, "low", True),
        ModelOption("gpt-6.1-terra", "GPT-6.1 Terra", _CODEX_ALL, "low", True),
        ModelOption("gpt-6-sol", "GPT-6-Sol", _CODEX_ALL, "medium", True),
        ModelOption("gpt-6-luna", "GPT-6-Luna", _CODEX_NO_ULTRA, "medium", True),
        ModelOption("gpt-5.6-sol", "GPT-5.6-Sol", _CODEX_ALL, "low", True),
        ModelOption("gpt-5.6-terra", "GPT-5.6-Terra", _CODEX_ALL, "medium", True),
        ModelOption("gpt-5.6-luna", "GPT-5.6-Luna", _CODEX_NO_ULTRA, "medium", True),
    ),
}


def builtin_option(provider_id: str | None, model: str) -> ModelOption | None:
    for option in BUILTIN.get(provider_id or CLAUDE, ()):
        if option.id == model:
            return option
    return None


def _base_model(model: str) -> str:
    """``deepseek-flash[1m]`` → ``deepseek-flash``（[1m] 是 Claude Code 自己的后缀）。"""
    return model.split("[", 1)[0]


# ── 解析在线列表 ─────────────────────────────────────


def parse_codex(rows: list[dict]) -> tuple[list[ModelOption], str | None]:
    """``model/list`` 的 data → 选项 + 它标的默认模型。隐藏的不要。"""
    options: list[ModelOption] = []
    default: str | None = None
    for m in rows:
        mid = str(m.get("model") or m.get("id") or "")
        if not mid or m.get("hidden"):
            continue
        efforts = sort_efforts(
            e.get("reasoningEffort") for e in m.get("supportedReasoningEfforts") or [] if isinstance(e, dict)
        )
        default_effort = m.get("defaultReasoningEffort")
        modalities = m.get("inputModalities")
        options.append(
            ModelOption(
                id=mid,
                name=str(m.get("displayName") or mid),
                efforts=efforts,
                default_effort=default_effort if default_effort in efforts else None,
                vision=("image" in modalities) if isinstance(modalities, list) else None,
            )
        )
        if m.get("isDefault"):
            default = mid
    return options, default


def parse_openai_list(provider_id: str, data: Any) -> list[ModelOption]:
    """OpenAI / Anthropic 风格的 ``{data: [{id, ...}]}``。各家多给的字段认得几个：

    - DeepSeek：``effort {supported_levels, default_level}``、``input_modalities``；
    - Kimi：``supports_image_in``；
    - OpenRouter：``name``、``architecture.input_modalities``；
    - Anthropic 风格：``display_name``。
    """
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise ValueError("列表格式不认识")
    support = effort_support(provider_id)
    options: list[ModelOption] = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("id"), str):
            continue
        mid = r["id"]
        try:
            check_model(mid)
        except ProviderError:
            continue
        efforts, default_effort = support.levels, support.default
        effort = r.get("effort")
        if support.levels and isinstance(effort, dict) and isinstance(effort.get("supported_levels"), list):
            # 只留 CLI 的 --effort 认得的：别的传过去 CLI 自己就拒了。
            efforts = tuple(e for e in sort_efforts(effort["supported_levels"]) if e in CLAUDE_EFFORTS)
            default_effort = effort.get("default_level") if effort.get("default_level") in efforts else None
        vision: bool | None = None
        if isinstance(r.get("supports_image_in"), bool):
            vision = r["supports_image_in"]
        modalities = r.get("input_modalities") or (r.get("architecture") or {}).get("input_modalities")
        if isinstance(modalities, list):
            vision = "image" in modalities
        name = r.get("name") or r.get("display_name") or mid
        options.append(ModelOption(mid, str(name)[:80], efforts, default_effort, vision))
    return options


# ── 取列表 ───────────────────────────────────────────


def list_url(provider_id: str, base_url: str) -> tuple[str, str] | None:
    """这家在线列模型的地址 + 风格（``openai`` / ``anthropic``）。None = 没有，只用内置。"""
    if provider_id == "qwen" or not base_url:
        return None
    parsed = urlparse(base_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    if provider_id == "deepseek":
        return f"{origin}/models", "openai"
    if provider_id == "kimi":
        return f"{origin}/v1/models", "openai"
    if provider_id == "openrouter":
        return f"{origin}/api/v1/models?supported_parameters=tools", "openai"
    # 自定义 / 智谱 / MiniMax：Anthropic 那种 /v1/models，试试看。
    return f"{base_url.rstrip('/')}/v1/models", "anthropic"


@dataclass(slots=True)
class _Cached:
    expires: float
    options: list[ModelOption]
    default: str | None
    source: str


@dataclass
class ModelCatalog:
    """每家的模型列表，在线拿 + 缓存 + 内置兜底。

    ``codex_list``、``http_transport``：测试换成假的。
    """

    registry: ProviderRegistry
    task_model: str = "opus"
    codex_list: Callable[[Launch], Awaitable[list[dict]]] | None = None
    http_transport: Any = None
    clock: Callable[[], float] = time.monotonic
    _cache: dict[str, _Cached] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)

    def forget(self, provider_id: str | None = None) -> None:
        if provider_id is None:
            self._cache.clear()
        else:
            self._cache.pop(provider_id, None)

    def default_model(self, provider_id: str | None) -> str:
        pid = provider_id or CLAUDE
        if pid == CLAUDE:
            return self.task_model or "opus"
        return self.registry.model_of(pid)

    async def list_models(self, provider_id: str | None) -> dict[str, Any]:
        """``GET /providers/{id}/models`` 的回答::

            {"provider": "codex", "default_model": "gpt-6.1-sol", "source": "online" | "builtin",
             "effort": true, "models": [{id, name, efforts: [{id, label}], default_effort, vision?}]}

        ``default_model`` 永远在 ``models`` 里（配的那个不在线上列表里也补进去，放第一个）。
        """
        pid = provider_id or CLAUDE
        if not is_known(pid):
            raise ProviderError(f"没有叫 {pid} 的 AI 接口")
        lock = self._locks.setdefault(pid, asyncio.Lock())
        async with lock:
            cached = self._cache.get(pid)
            if cached is None or cached.expires <= self.clock():
                cached = await self._fetch(pid)
                self._cache[pid] = cached
        default = self.default_model(pid)
        options = list(cached.options)
        options = _merge_default(pid, options, default)
        support = effort_support(pid)
        return {
            "provider": pid,
            "default_model": default,
            "source": cached.source,
            "effort": bool(support.levels) or support.per_model,
            "models": [o.view() for o in options[:MAX_MODELS]],
        }

    async def _fetch(self, pid: str) -> _Cached:
        now = self.clock()
        builtin = list(BUILTIN.get(pid, ()))
        if pid == CLAUDE:
            return _Cached(now + CACHE_TTL, builtin, None, "builtin")
        try:
            options = await self._fetch_online(pid)
        except Exception as exc:  # 拿不到就内置：新建会话页不该因为这一下出错
            log.info("在线取模型列表失败，用内置的", provider=pid, error=exc.__class__.__name__)
            return _Cached(now + FAIL_TTL, builtin, None, "builtin")
        if not options:
            return _Cached(now + FAIL_TTL, builtin, None, "builtin")
        log.info("在线取到模型列表", provider=pid, count=len(options))
        return _Cached(now + CACHE_TTL, options, None, "online")

    async def _fetch_online(self, pid: str) -> list[ModelOption]:
        kind = self.registry.kind_of(pid)
        if kind == KIND_CODEX:
            launch = await asyncio.to_thread(self.registry.launch, pid)
            assert launch is not None
            if self.codex_list is not None:
                rows = await self.codex_list(launch)
            else:
                from .codex_runner import list_codex_models

                rows = await list_codex_models(launch, codex_bin=self.registry.codex_bin)
            options, _ = parse_codex(rows)
            return options
        provider = await asyncio.to_thread(self.registry.get, pid)
        target = list_url(pid, provider.base_url)
        if target is None or not provider.configured:
            return []
        url, style = target
        launch = await asyncio.to_thread(self.registry.launch, pid)
        assert launch is not None
        key = launch.env["ANTHROPIC_AUTH_TOKEN"]
        headers = {"authorization": f"Bearer {key}"}
        if style == "anthropic":
            headers |= {"x-api-key": key, "anthropic-version": "2023-06-01"}
        import httpx

        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT, transport=self.http_transport) as http:
            response = await http.get(url, headers=headers)
        if response.status_code >= 400:
            raise ValueError(f"HTTP {response.status_code}")
        return parse_openai_list(pid, response.json())


def _merge_default(pid: str, options: list[ModelOption], default: str) -> list[ModelOption]:
    """配的默认模型放第一个。线上列表里只有不带 [1m] 的那个时，用配的（带 [1m]）顶替它。"""
    if not default:
        return options
    for i, option in enumerate(options):
        if option.id == default:
            return [option, *options[:i], *options[i + 1:]]
    base = _base_model(default)
    for i, option in enumerate(options):
        if option.id == base:
            merged = ModelOption(default, f"{option.name}（{default[len(base):]}）" if default != base else option.name,
                                 option.efforts, option.default_effort, option.vision)
            return [merged, *options[:i], *options[i + 1:]]
    support = effort_support(pid)
    known = builtin_option(pid, default)
    extra = known or ModelOption(default, default, support.levels, support.default)
    return [extra, *options]


# ── 校验 ─────────────────────────────────────────────


def check_choice(provider_id: str | None, provider_name: str, model: str | None, effort: str | None) -> tuple[str | None, str | None]:
    """App 选的模型 / 强度 → 能存的值（空串 / None = 用默认）。不对就抛 ProviderError（中文）。

    模型名只查格式（各家认不认，跑起来才知道——那时报错会说清是哪家、哪个模型）。
    强度：这家没这回事就拒；走 Claude Code 的只收 CLI 认的那五档。
    """
    chosen_model = check_model(model) if model and model.strip() else None
    chosen_effort = (effort or "").strip().lower() or None
    if chosen_effort is None:
        return chosen_model, None
    support = effort_support(provider_id)
    if not support.levels and not support.per_model:
        raise ProviderError(f"{provider_name} 不支持调强度")
    if not _EFFORT_RE.match(chosen_effort):
        raise ProviderError(f"不认识的强度：{chosen_effort}")
    if (provider_id or CLAUDE) != CODEX and chosen_effort not in CLAUDE_EFFORTS:
        raise ProviderError(f"{provider_name} 没有「{effort_label(chosen_effort)}」这一档")
    return chosen_model, chosen_effort


# ── 会话上的胶囊 ─────────────────────────────────────


def short_label(provider_id: str | None, model: str) -> str:
    """胶囊上的模型名：内置里有中文名的用内置的（去掉括号说明），没有就用 id。"""
    option = builtin_option(provider_id, model)
    if option is not None and option.name and provider_id not in (CODEX,):
        return option.name.split("（", 1)[0]
    return model


def session_model_view(provider_id: str | None, model: str | None, effort: str | None, *, default_model: str) -> dict[str, Any]:
    """会话视图里的几个字段（:func:`task_server.store.session_view` 的 ``model_view``）。

    - ``model``：这一轮会用的模型（没选 = 默认那个）；``model_custom``：是不是会话里选过的；
    - ``effort``：会话里选的强度（None = 默认）；``effort_label``：胶囊上显示的
      （没选时，内置列表知道默认档就显示默认档，不知道就空）；
    - ``effort_supported``：这家有没有强度这回事（没有 App 就不显示那一栏）。
    """
    pid = provider_id or CLAUDE
    current = model or default_model
    support = effort_support(pid)
    shown = effort
    if shown is None and current:
        option = builtin_option(pid, current)
        shown = option.default_effort if option is not None else support.default
    return {
        "model": current or None,
        "model_label": short_label(pid, current) if current else "",
        "model_custom": bool(model),
        "effort": effort,
        "effort_label": effort_label(shown) if (support.levels or support.per_model) else "",
        "effort_supported": bool(support.levels) or support.per_model,
    }


__all__ = [
    "BUILTIN",
    "CLAUDE_EFFORTS",
    "EFFORTS",
    "EFFORT_LABELS",
    "EffortSupport",
    "ModelCatalog",
    "ModelOption",
    "check_choice",
    "effort_label",
    "effort_support",
    "list_url",
    "parse_codex",
    "parse_openai_list",
    "session_model_view",
]
