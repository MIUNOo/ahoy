# SPDX-License-Identifier: AGPL-3.0-only
"""选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）。

会话钉的是**哪家**（provider，建的时候定、不改）；**哪个模型、多大强度**可以在会话里改，
下一句起生效。这里管三件事：

1. **每家有哪些模型**：能在运行时问就在运行时问（缓存 10 分钟），问不到用内置的
   （:data:`BUILTIN`，**只是兜底**，回答里 ``source`` 是 ``builtin``）；列表最后
   App 永远加一项「自定义…」让用户自己敲。来源对过官方文档 / CLI（2026-11-14，2026-12-12 重查）：

   - Codex：``codex app-server`` 的 ``model/list``，每个模型自带
     ``supportedReasoningEfforts`` 和 ``defaultReasoningEffort``。**给哪些模型由装着的 codex
     版本决定**：目录里每个模型有 ``minimal_client_version``，CLI 太老就拿不到新模型
     （0.160.0 拿不到要 0.166.0 的 gpt-6.2-sol、要 0.177.0 的 gpt-6.3-astra）——这时要升级的是 CLI，
     日志里会说；内置表兜底时也按装着的版本筛；
   - Claude（本机登录）：问装着的 ``claude`` 自己（Agent SDK 握手回的 ``models``，就是 ``/model``
     里那一份；不发对话请求），最新别名（opus / sonnet / haiku / fable）永远排最前；问不到用内置的；
   - DeepSeek：``GET https://api.deepseek.com/models``（api-docs.deepseek.com/api/list-models），
     每个模型带 ``effort.supported_levels`` / ``default_level``；
   - Kimi：``GET https://api.moonshot.cn/v1/models``（platform.kimi.com/docs/api/list-models），
     带 ``supports_image_in``；
   - OpenRouter：``GET https://openrouter.ai/api/v1/models?supported_parameters=tools&sort=newest``
     （要 Key），只留能调工具的、新的在前（几百个里只给前 120 个）；``~anthropic/…-latest`` 别名排最前；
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
# 上一次在线拿到过、这一次没拿到（断网、那家抽风）：先接着用上一次的，但最多用这么久，
# 过了就老老实实退回内置的——不让一份很久以前的「在线」列表一直冒充新的。
STALE_MAX = 6 * 3600.0
FETCH_TIMEOUT = 10.0
# 问 claude 自己要起一次命令行（一两秒）。不让它卡住列表：见 ModelCatalog._claude。
CLAUDE_LIST_TIMEOUT = 20.0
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
    # codex 0.177 的 gpt-6.3-astra 新增的一档（models.json 里排在 ultra 之后）。
    "persistent": "持续",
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
    # 下面两个只在内置表里用，不给 App。
    # ``latest``：这是个「永远指最新」的别名——在线列表合进来时它们排最前。
    latest: bool = False
    # ``min_cli``：命令行至少要这个版本才用得了（Codex 目录里的 minimal_client_version）。
    min_cli: str = ""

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


def _same(provider_id: str, *rows: tuple, latest: int = 0) -> tuple[ModelOption, ...]:
    """内置列表：档位都用这家的那套。前 ``latest`` 行是「永远指最新」的别名。"""
    support = effort_support(provider_id)
    return tuple(
        ModelOption(id=r[0], name=r[1], efforts=support.levels, default_effort=support.default,
                    vision=r[2] if len(r) > 2 else None, latest=i < latest)
        for i, r in enumerate(rows)
    )


_CODEX_ALL = ("low", "medium", "high", "xhigh", "max", "ultra")
_CODEX_NO_ULTRA = ("low", "medium", "high", "xhigh", "max")
_CODEX_PERSISTENT = (*_CODEX_ALL, "persistent")

# 内置列表：**兜底用**——运行时问得到就不用它（见 ModelCatalog）。第一项不一定是默认：默认是控制台
# 配的那个，见 list_models。每家后面记着从哪查的、哪天查的；下次更新照着同一个地方重查。
BUILTIN: dict[str, tuple[ModelOption, ...]] = {
    # 2026-12-12 查：
    #   别名（--model 收的）：https://code.claude.com/docs/en/model-config
    #     default / best / fable / opus / sonnet / haiku / opus[1m] / sonnet[1m] / opusplan；
    #     Anthropic API 上 opus → Opus 5.5、sonnet → Sonnet 5.5、haiku → Haiku 5.5、fable → Fable 5.2。
    #   全名：https://platform.claude.com/docs/en/about-claude/models/overview 的「Latest models」
    #     claude-fable-5-2 / claude-opus-5-5 / claude-sonnet-5-5 / claude-haiku-5-5（Fable 5.1 还在「All models」里）。
    # 别名由命令行自己解析成最新的，所以它们不会过期；会过期的是下面那几个全名。
    CLAUDE: _same(
        CLAUDE,
        ("opus", "Opus（最新）"),
        ("sonnet", "Sonnet（最新）"),
        ("haiku", "Haiku（最新）"),
        ("fable", "Fable（最新）"),
        ("claude-fable-5-2", "Claude Fable 5.2"),
        ("claude-opus-5-5", "Claude Opus 5.5"),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
        ("claude-haiku-5-5", "Claude Haiku 5.5"),
        ("claude-fable-5-1", "Claude Fable 5.1"),
        latest=4,
    ),
    # 2026-12-12 查，没变：https://api-docs.deepseek.com/guides/anthropic_api（flash 收图，v4-pro 不收）、
    # https://api-docs.deepseek.com/api/list-models（示例里就这两个）。
    "deepseek": _same(
        "deepseek",
        ("deepseek-flash[1m]", "DeepSeek Flash（1M 上下文）", True),
        ("deepseek-v4-pro", "DeepSeek V4 Pro", False),
    ),
    # 2026-12-12 查，没变：https://platform.kimi.com/docs/guide/claude-code-kimi（各档都配 kimi-k3[1m]）、
    # https://platform.kimi.com/docs/api/list-models（示例是 kimi-k3.1-pro）。
    "kimi": _same(
        "kimi",
        ("kimi-k3[1m]", "Kimi K3（1M 上下文）", True),
        ("kimi-k3.1-pro", "Kimi K3.1 Pro"),
    ),
    # 2026-12-12 查，没变：https://docs.bigmodel.cn/cn/guide/develop/claude
    # （推荐 opus / sonnet 档配 glm-5.2[1m]，haiku 档 glm-4.7）。
    "glm": _same(
        "glm",
        ("glm-5.2", "GLM-5.2"),
        ("glm-5.2[1m]", "GLM-5.2（1M 上下文）"),
        ("glm-4.7", "GLM-4.7"),
    ),
    # 2026-12-12 查：https://help.aliyun.com/zh/model-studio/claude-code（按量付费的例子还是
    # qwen3.7-max + qwen3.6-flash；Token Plan 的例子用 qwen4-max / qwen3.8-flash；Coding Plan 用 qwen3.7-plus）、
    # https://help.aliyun.com/zh/model-studio/models（文本生成第一个是 qwen4-max）。
    # qwen4-max 是这次加的；它在北京地域按量付费的地址上能不能用，文档没明说。
    "qwen": _same(
        "qwen",
        ("qwen4-max", "Qwen4 Max"),
        ("qwen3.8-max", "Qwen3.8 Max"),
        ("qwen3.7-max", "Qwen3.7 Max"),
        ("qwen3.7-plus", "Qwen3.7 Plus"),
        ("qwen3.8-flash", "Qwen3.8 Flash"),
        ("qwen3.6-flash", "Qwen3.6 Flash"),
    ),
    # 2026-12-12 查：https://platform.minimax.cn/docs/token-plan/claude-code 现在各档都配 MiniMax-M4[1m]
    # （CLAUDE_CODE_AUTO_COMPACT_WINDOW=524288、CLAUDE_CODE_EFFORT_LEVEL=max），不再提 M3.1-Flash。
    # M4 是这次加的；出厂默认还没换（见 providers.PRESETS 那里的说明）。
    "minimax": _same(
        "minimax",
        ("MiniMax-M4[1m]", "MiniMax M4（1M 上下文）"),
        ("MiniMax-M4", "MiniMax M4"),
        ("MiniMax-M3.1-Flash[1m]", "MiniMax M3.1 Flash（1M 上下文）"),
        ("MiniMax-M3.1-Flash", "MiniMax M3.1 Flash"),
    ),
    # 2026-12-12 查：https://openrouter.ai/docs/guides/guides/claude-code-integration
    # （~anthropic/claude-{fable,opus,sonnet}-latest[1m]、~anthropic/claude-haiku-latest）。
    # 这几个别名由 OpenRouter 指到最新的，不会过期。
    "openrouter": _same(
        "openrouter",
        ("~anthropic/claude-sonnet-latest", "Claude Sonnet（最新，经 OpenRouter）", True),
        ("~anthropic/claude-haiku-latest", "Claude Haiku（最新，经 OpenRouter）", True),
        ("~anthropic/claude-opus-latest[1m]", "Claude Opus（最新，经 OpenRouter）", True),
        ("~anthropic/claude-fable-latest[1m]", "Claude Fable（最新，经 OpenRouter）", True),
        latest=4,
    ),
    CUSTOM: (),
    # 2026-12-12 查：codex 源码里随命令行带的目录
    #   https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/models-manager/models.json
    # （visibility=list 的，按 priority 排；min_cli 就是那里的 minimal_client_version），对过
    #   https://developers.openai.com/codex/models（最新是 gpt-6.3-astra，日常推荐 gpt-6.2-sol；
    #   gpt-5.6-sol / gpt-5.6-terra 2026-12-02 起从选单里拿掉，gpt-5.5 只剩 API Key 能用）。
    # 在线拿不到时用，而且只给装着的 codex 版本用得了的（ModelCatalog._codex_builtin）。
    CODEX: (
        ModelOption("gpt-6.3-astra", "GPT-6.3-Astra", _CODEX_PERSISTENT, "low", True, min_cli="0.177.0"),
        ModelOption("gpt-6.2-sol", "GPT-6.2-Sol", _CODEX_ALL, "low", True, min_cli="0.166.0"),
        ModelOption("gpt-6.2-astra", "GPT-6.2-Astra", _CODEX_ALL, "low", True, min_cli="0.166.0"),
        ModelOption("gpt-6.1-terra", "GPT-6.1 Terra", _CODEX_ALL, "low", True, min_cli="0.159.0"),
        ModelOption("gpt-6.1-sol", "GPT-6.1-Sol", _CODEX_ALL, "low", True, min_cli="0.153.0"),
        ModelOption("gpt-6-astra", "GPT-6-Astra", _CODEX_ALL, "low", True, min_cli="0.153.0"),
        ModelOption("gpt-6-sol", "GPT-6-Sol", _CODEX_ALL, "medium", True, min_cli="0.155.0"),
        ModelOption("gpt-6-luna", "GPT-6-Luna", _CODEX_NO_ULTRA, "medium", True, min_cli="0.155.0"),
        ModelOption("gpt-5.6-luna", "GPT-5.6-Luna", _CODEX_NO_ULTRA, "medium", True, min_cli="0.144.0"),
    ),
}


def _version_tuple(text: str) -> tuple[int, ...]:
    """``0.177.3`` / ``codex-cli 0.160.0`` → ``(0, 177, 3)``。认不出来是空元组。"""
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(part) for part in match.groups()) if match else ()


def usable_with_cli(options, cli_version: str) -> list[ModelOption]:
    """内置表里装着的命令行用得了的那些。版本不知道就全给（宁可多给一个跑起来报错的，不少给）。"""
    have = _version_tuple(cli_version)
    if not have:
        return list(options)
    return [o for o in options if not o.min_cli or _version_tuple(o.min_cli) <= have]


def codex_default_for(cli_version: str, preferred: str) -> str:
    """Codex 没存过模型时用哪个（2026-12-13）：``preferred``（出厂默认）装着的 CLI 跑得了就用它；

    跑不了（CLI 太老）就退到内置表里它跑得了的最新那个——先在同一档里找（``-sol`` 找 ``-sol``，
    表是从新到旧排的），同档一个都没有再拿表里第一个能用的。版本不知道、或者 ``preferred`` 不在表里：
    照旧用 ``preferred``（宁可跑起来报「不认这个模型」，也不替人换一个）。
    """
    table = BUILTIN[CODEX]
    wanted = next((o for o in table if o.id == preferred), None)
    usable = usable_with_cli(table, cli_version)
    if wanted is None or wanted in usable or not usable:
        return preferred
    family = preferred.rsplit("-", 1)[-1]
    same = [o for o in usable if o.id.rsplit("-", 1)[-1] == family]
    return (same or usable)[0].id


def codex_too_old_for(cli_version: str) -> ModelOption | None:
    """装着的 codex 跑不了的最新那个内置模型（要给人看「升级到多少」）。够新 / 版本不知道 = None。"""
    have = _version_tuple(cli_version)
    if not have:
        return None
    too_new = [o for o in BUILTIN[CODEX] if o.min_cli and _version_tuple(o.min_cli) > have]
    return max(too_new, key=lambda o: _version_tuple(o.min_cli)) if too_new else None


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


def parse_claude(rows: Any) -> list[ModelOption]:
    """``claude`` 握手回的 ``models``（Agent SDK 文档里的 ``ModelInfo[]``，和 ``/model`` 是同一份）::

        {"value": "opus", "displayName": "Opus", "description": "…",
         "supportsEffort": true, "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]}

    ``default`` 那一项不要：App 里「不选」本来就是默认，再来一个叫「默认」的会分不清是谁的默认。
    """
    if not isinstance(rows, list):
        raise ValueError("列表格式不认识")
    options: list[ModelOption] = []
    for r in rows:
        if not isinstance(r, dict) or not isinstance(r.get("value"), str):
            continue
        try:
            mid = check_model(r["value"])
        except ProviderError:
            continue
        if mid == "default" or any(o.id == mid for o in options):
            continue
        efforts: tuple[str, ...] = CLAUDE_EFFORTS
        if r.get("supportsEffort") is False:
            efforts = ()
        elif isinstance(r.get("supportedEffortLevels"), list):
            efforts = tuple(e for e in sort_efforts(r["supportedEffortLevels"]) if e in CLAUDE_EFFORTS)
        options.append(ModelOption(mid, str(r.get("displayName") or mid)[:80], efforts))
    return options


def latest_first(provider_id: str, online: list[ModelOption]) -> list[ModelOption]:
    """在线列表前面垫上这家「永远指最新」的别名（内置表里标了 ``latest`` 的）。

    别名在线上也有的话，档位用线上那份、名字和位置用我们的；Claude 再把内置的全名补在最后
    （命令行给的往往只有别名，钉某个版本的人还选得到）。
    """
    builtin = BUILTIN.get(provider_id, ())
    aliases = [o for o in builtin if o.latest]
    if not aliases:
        return online
    by_id = {o.id: o for o in online}
    merged = [
        ModelOption(a.id, a.name, by_id[a.id].efforts if a.id in by_id else a.efforts,
                    a.default_effort, a.vision if a.vision is not None else None)
        for a in aliases
    ]
    seen = {o.id for o in merged}
    merged += [o for o in online if o.id not in seen]
    if provider_id == CLAUDE:
        seen = {o.id for o in merged}
        merged += [o for o in builtin if o.id not in seen]
    return merged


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
        # sort=newest：能调工具的有几百个，我们只给前 MAX_MODELS 个——不写的话顺序没有保证，
        # 新模型可能正好排在被截掉的那一段（openrouter.ai/docs/api/api-reference/models/get-models）。
        return f"{origin}/api/v1/models?supported_parameters=tools&sort=newest", "openai"
    # 自定义 / 智谱 / MiniMax：Anthropic 那种 /v1/models，试试看。
    return f"{base_url.rstrip('/')}/v1/models", "anthropic"


@dataclass(slots=True)
class _Cached:
    expires: float
    options: list[ModelOption]
    default: str | None
    source: str
    # 这份列表是什么时候真的从线上拿到的（内置兜底的是 None）。
    fetched: float | None = None


async def list_claude_models(claude_bin: str | None) -> list[dict]:
    """问装着的 ``claude`` 它有哪些模型：起命令行、握手（``initialize``）、读回话里的 ``models``、关掉。

    握手回的就是 ``/model`` 里那一份（Agent SDK 的 ``supportedModels()`` / ``get_server_info()``）。
    **不发对话请求、不花额度**；没登录也握得上手。工作目录用临时目录，不碰任何项目。
    """
    import tempfile

    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    from .runner import resolve_cli_path

    options = ClaudeAgentOptions(
        cli_path=resolve_cli_path(claude_bin or "claude"), cwd=tempfile.gettempdir(),
        allowed_tools=[], permission_mode="default",
    )
    client = ClaudeSDKClient(options=options)
    try:
        await client.connect()
        info = await client.get_server_info()
    finally:
        await client.disconnect()
    rows = (info or {}).get("models")
    if not isinstance(rows, list):
        raise ValueError("握手的回话里没有模型列表")
    return rows


@dataclass
class ModelCatalog:
    """每家的模型列表：运行时问 + 缓存 + 内置兜底。

    - 问到了：缓存 :data:`CACHE_TTL`，``source`` 是 ``online``；
    - 没问到：以前问到过、还不算太旧（:data:`STALE_MAX`）就接着用那一份，否则用内置的
      （``source`` 是 ``builtin``）；:data:`FAIL_TTL` 之后再试；
    - Claude 要起一次命令行才问得到，不让它卡住列表：第一次先给内置的、后台去问，问到了下一次就是
      新的；``fresh=True``（App / 控制台点了刷新）才等它。

    ``codex_list``、``claude_list``、``codex_version``、``http_transport``：测试换成假的。
    没给 ``claude_list`` 而且接口表没接本机命令行（``registry.local``，测试和老接线）时，Claude 只用内置的。
    """

    registry: ProviderRegistry
    task_model: str = "opus"
    codex_list: Callable[[Launch], Awaitable[list[dict]]] | None = None
    claude_list: Callable[[], Awaitable[list[dict]]] | None = None
    codex_version: Callable[[], str] | None = None
    http_transport: Any = None
    clock: Callable[[], float] = time.monotonic
    _cache: dict[str, _Cached] = field(default_factory=dict)
    _locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    _refreshing: dict[str, asyncio.Task] = field(default_factory=dict)
    _warned: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        # 「装着的 codex 是哪一版」只有一个答案：列表和默认模型都问接口表（测试给的假版本也交给它）。
        if self.codex_version is not None:
            self.registry.codex_version = self.codex_version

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

    async def list_models(self, provider_id: str | None, *, fresh: bool = False) -> dict[str, Any]:
        """``GET /providers/{id}/models`` 的回答::

            {"provider": "codex", "default_model": "gpt-6.2-sol", "source": "online" | "builtin",
             "effort": true, "models": [{id, name, efforts: [{id, label}], default_effort, vision?}]}

        ``default_model`` 永远在 ``models`` 里（配的那个不在线上列表里也补进去，放第一个）。
        ``fresh``：调用方刚 :meth:`forget` 过、要现拿的——Claude 这时等命令行答完再回。
        """
        pid = provider_id or CLAUDE
        if not is_known(pid):
            raise ProviderError(f"没有叫 {pid} 的 AI 接口")
        if pid == CLAUDE and not fresh:
            cached = self._claude_without_waiting()
        else:
            cached = await self._current(pid)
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

    async def _current(self, pid: str) -> _Cached:
        lock = self._locks.setdefault(pid, asyncio.Lock())
        async with lock:
            cached = self._cache.get(pid)
            if cached is None or cached.expires <= self.clock():
                cached = await self._fetch(pid, cached)
                self._cache[pid] = cached
        return cached

    def _claude_without_waiting(self) -> _Cached:
        """Claude：有没过期的就用；没有就先给手上那份（没有就是内置的），后台去问。"""
        cached = self._cache.get(CLAUDE)
        if cached is not None and cached.expires > self.clock():
            return cached
        if self._claude_source() is not None:
            task = self._refreshing.get(CLAUDE)
            if task is None or task.done():
                task = asyncio.get_running_loop().create_task(self._current(CLAUDE), name="claude-models")
                task.add_done_callback(lambda t: t.cancelled() or t.exception())  # 不让异常没人领
                self._refreshing[CLAUDE] = task
        if cached is not None:
            return cached
        return _Cached(self.clock(), list(BUILTIN[CLAUDE]), None, "builtin")

    def _claude_source(self) -> Callable[[], Awaitable[list[dict]]] | None:
        if self.claude_list is not None:
            return self.claude_list
        local = getattr(self.registry, "local", None)
        if local is None:
            return None
        return lambda: list_claude_models(local.claude_bin)

    async def _fetch(self, pid: str, previous: _Cached | None = None) -> _Cached:
        now = self.clock()
        if pid == CLAUDE and self._claude_source() is None:
            return _Cached(now + CACHE_TTL, list(BUILTIN[CLAUDE]), None, "builtin")
        try:
            options = await self._fetch_online(pid)
        except Exception as exc:  # 拿不到就内置：新建会话页不该因为这一下出错
            log.info("在线取模型列表失败", provider=pid, error=exc.__class__.__name__)
            options = []
        if options:
            log.info("在线取到模型列表", provider=pid, count=len(options))
            self._note_old_codex(pid, options)
            return _Cached(now + CACHE_TTL, latest_first(pid, options), None, "online", fetched=now)
        if previous is not None and previous.fetched is not None and now - previous.fetched < STALE_MAX:
            # 上一次在线拿到的还不算太旧：接着用，过一会儿再试。
            return _Cached(now + FAIL_TTL, previous.options, previous.default, previous.source, previous.fetched)
        builtin = self._codex_builtin() if pid == CODEX else list(BUILTIN.get(pid, ()))
        log.info("用内置的模型列表（兜底）", provider=pid, count=len(builtin))
        return _Cached(now + FAIL_TTL, builtin, None, "builtin")

    # ── Codex：给哪些模型取决于装着的命令行版本 ──

    def _codex_cli_version(self) -> str:
        if self.codex_version is not None:
            return self.codex_version()
        return self.registry._codex_cli_version()

    def _codex_builtin(self) -> list[ModelOption]:
        """内置表里装着的 codex 用得了的那些（太新的模型它跑不了，给出来只会报错）。"""
        return usable_with_cli(BUILTIN[CODEX], self._codex_cli_version())

    def _note_old_codex(self, pid: str, online: list[ModelOption]) -> None:
        """线上列表里没有内置表知道的新模型，而且是因为装着的 codex 太老：日志里说一次怎么办。"""
        if pid != CODEX:
            return
        version = self._codex_cli_version()
        have = _version_tuple(version)
        if not have:
            return
        ids = {o.id for o in online}
        missing = [o for o in BUILTIN[CODEX] if o.id not in ids and o.min_cli and _version_tuple(o.min_cli) > have]
        key = f"{version}:{','.join(o.id for o in missing)}"
        if not missing or key in self._warned:
            return
        self._warned.add(key)
        log.warning(
            "装着的 codex 太老，拿不到新模型：升级 Codex CLI 后列表里就有了",
            installed=version, missing=[o.id for o in missing],
            needs=max((o.min_cli for o in missing), key=_version_tuple),
        )

    async def _fetch_online(self, pid: str) -> list[ModelOption]:
        if pid == CLAUDE:
            source = self._claude_source()
            assert source is not None
            return parse_claude(await asyncio.wait_for(source(), timeout=CLAUDE_LIST_TIMEOUT))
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
    "codex_too_old_for",
    "effort_label",
    "effort_support",
    "latest_first",
    "list_claude_models",
    "list_url",
    "parse_claude",
    "parse_codex",
    "parse_openai_list",
    "session_model_view",
    "usable_with_cli",
]
