# SPDX-License-Identifier: AGPL-3.0-only
"""选模型和强度（2026-11-14，docs/2026-11-14-选模型和强度.md）。

钉住几件事：

- 没选模型 / 强度的会话**什么都不多传**（Claude 那条路和以前逐字段一样）；
- 选了的：Claude 走 ``model=`` + ``effort=``，第三方的 env 换主模型但小模型不跟，
  Codex 进 ``turn/start``；会话里改了下一轮就用新的；
- 列表：在线拿得到用在线的（缓存），拿不到用内置的，配的默认模型永远在第一个；
- 没强度这回事的接口拒掉强度；不认的模型名报错说清是哪家、哪个模型；
- 老库补列后 = 默认。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from task_server import codex_runner
from task_server import executor as executor_module
from task_server import runner as runner_module
from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor
from task_server.models import (
    BUILTIN,
    CACHE_TTL,
    FAIL_TTL,
    STALE_MAX,
    ModelCatalog,
    check_choice,
    effort_label,
    latest_first,
    list_url,
    parse_claude,
    parse_codex,
    parse_openai_list,
    session_model_view,
    usable_with_cli,
)
from task_server.providers import CODEX, PRESETS, MemoryKeys, ProviderError, ProviderRegistry, check_model
from task_server.runner import RunResult
from task_server.runtime_state import AutoMode, PlanMode
from task_server.store import TaskStatus, TaskStore

SECRET = "sk-test-models-0000"


class FixedLogin:
    def __init__(self, state):
        self._state = state

    def state(self):
        return self._state

    def forget(self):
        pass

    @property
    def binary(self):
        return "codex"


def registry(tmp_path, keys=None, **kwargs) -> ProviderRegistry:
    return ProviderRegistry(tmp_path / "providers.json", MemoryKeys(keys), **kwargs)


CODEX_ROWS = [
    {
        "id": "gpt-a", "model": "gpt-a", "displayName": "GPT-A", "isDefault": True, "hidden": False,
        "defaultReasoningEffort": "low",
        "supportedReasoningEfforts": [{"reasoningEffort": e, "description": ""} for e in ("ultra", "low", "high")],
        "inputModalities": ["text", "image"],
    },
    {"id": "gpt-h", "model": "gpt-h", "displayName": "H", "isDefault": False, "hidden": True,
     "defaultReasoningEffort": "low", "supportedReasoningEfforts": []},
]


# claude 握手回的 models（Agent SDK 的 ModelInfo）。
CLAUDE_ROWS = [
    {"value": "default", "displayName": "Default (recommended)", "description": ""},
    {"value": "opus", "displayName": "Opus", "description": "", "supportsEffort": True,
     "supportedEffortLevels": ["low", "medium", "high", "xhigh", "max"]},
    {"value": "sonnet[1m]", "displayName": "Sonnet (1M)", "supportsEffort": True,
     "supportedEffortLevels": ["max", "low", "high", "weird"]},
    {"value": "haiku", "displayName": "Haiku", "supportsEffort": False},
    {"value": "bad name", "displayName": "x"},
    {"value": "opus", "displayName": "again"},
    {"value": "claude-next-9", "displayName": "Next 9"},
    "garbage",
]


# ── 解析 ─────────────────────────────────────────────


class TestParse:
    def test_codex_listing(self):
        options, default = parse_codex(CODEX_ROWS)
        assert default == "gpt-a"
        assert [o.id for o in options] == ["gpt-a"]  # 隐藏的不要
        assert options[0].efforts == ("low", "high", "ultra")  # 从低到高
        assert options[0].default_effort == "low" and options[0].vision is True

    def test_deepseek_listing_keeps_effort_levels(self):
        data = {"object": "list", "data": [
            {"id": "deepseek-flash", "object": "model", "owned_by": "deepseek",
             "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"},
             "input_modalities": ["text", "image"]},
        ]}
        [option] = parse_openai_list("deepseek", data)
        assert option.efforts == ("low", "high", "max") and option.default_effort == "high"
        assert option.vision is True

    def test_kimi_listing_uses_provider_levels(self):
        data = {"data": [{"id": "kimi-k3.1-pro", "supports_image_in": False}, {"id": "bad name"}]}
        [option] = parse_openai_list("kimi", data)
        assert option.vision is False and "max" in option.efforts

    def test_openrouter_has_no_effort(self):
        data = {"data": [{"id": "x/y", "name": "Y", "architecture": {"input_modalities": ["text"]}}]}
        [option] = parse_openai_list("openrouter", data)
        assert option.efforts == () and option.name == "Y"

    def test_garbage_is_refused(self):
        with pytest.raises(ValueError):
            parse_openai_list("kimi", {"nope": 1})

    def test_list_urls(self):
        assert list_url("deepseek", "https://api.deepseek.com/anthropic") == ("https://api.deepseek.com/models", "openai")
        assert list_url("kimi", "https://api.moonshot.cn/anthropic") == ("https://api.moonshot.cn/v1/models", "openai")
        assert list_url("openrouter", "https://openrouter.ai/api")[0].startswith("https://openrouter.ai/api/v1/models")
        assert list_url("glm", "https://open.bigmodel.cn/api/anthropic") == (
            "https://open.bigmodel.cn/api/anthropic/v1/models", "anthropic")
        assert list_url("qwen", "https://dashscope.aliyuncs.com/apps/anthropic") is None

    def test_labels(self):
        assert [effort_label(e) for e in ("low", "medium", "high", "xhigh", "max", "minimal")] == [
            "低", "中", "高", "极高", "最高", "最低"]
        assert effort_label("weird") == "weird" and effort_label(None) == ""
        assert effort_label("persistent") == "持续"

    def test_openrouter_asks_for_the_newest_first(self):
        """能调工具的有几百个、只给前 120 个：不指定顺序的话新模型可能正好被截掉。"""
        url, style = list_url("openrouter", "https://openrouter.ai/api")
        assert url == "https://openrouter.ai/api/v1/models?supported_parameters=tools&sort=newest" and style == "openai"

    def test_claude_listing(self):
        options = parse_claude(CLAUDE_ROWS)
        assert [o.id for o in options] == ["opus", "sonnet[1m]", "haiku", "claude-next-9"]  # default、坏名字、重复的不要
        by_id = {o.id: o for o in options}
        assert by_id["opus"].efforts == ("low", "medium", "high", "xhigh", "max")
        assert by_id["sonnet[1m]"].efforts == ("low", "high", "max")  # 只留命令行认的，从低到高
        assert by_id["haiku"].efforts == ()
        assert by_id["claude-next-9"].name == "Next 9"
        with pytest.raises(ValueError):
            parse_claude({"models": []})

    def test_latest_aliases_stay_first(self):
        merged = latest_first("claude", parse_claude(CLAUDE_ROWS))
        ids = [o.id for o in merged]
        assert ids[:4] == ["opus", "sonnet", "haiku", "fable"], "「最新」别名永远在最前"
        assert ids[4:6] == ["sonnet[1m]", "claude-next-9"], "命令行多给的跟在后面"
        assert ids[6:] == [o.id for o in BUILTIN["claude"] if not o.latest], "内置的全名补在最后"
        assert merged[0].name == "Opus（最新）" and merged[2].efforts == (), "名字用我们的，档位用命令行给的"
        router = latest_first("openrouter", parse_openai_list("openrouter", {"data": [
            {"id": "new/model"}, {"id": "~anthropic/claude-haiku-latest"}]}))
        assert [o.id for o in router] == [o.id for o in BUILTIN["openrouter"]] + ["new/model"]
        plain = parse_openai_list("kimi", {"data": [{"id": "kimi-x"}]})
        assert latest_first("kimi", plain) == plain, "没有别名的那几家原样"


class TestBuiltinTables:
    """内置表是兜底。这里只钉它自己说得通；对不对得上官方，靠表旁边记的来源和日期重查。"""

    def test_every_id_is_a_valid_model_name(self):
        for pid, options in BUILTIN.items():
            assert len({o.id for o in options}) == len(options), pid
            for option in options:
                assert check_model(option.id) == option.id

    def test_every_preset_default_is_offered(self):
        for preset in PRESETS:
            if preset.model:
                assert any(o.id == preset.model for o in BUILTIN[preset.id]), preset.id

    def test_claude_aliases_come_first_and_the_pinned_names_are_current(self):
        ids = [o.id for o in BUILTIN["claude"]]
        assert ids[:4] == ["opus", "sonnet", "haiku", "fable"]
        assert [o.latest for o in BUILTIN["claude"]] == [True] * 4 + [False] * (len(ids) - 4)
        assert {"claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"} <= set(ids)

    def test_codex_newest_first_and_each_needs_a_cli_version(self):
        ids = [o.id for o in BUILTIN[CODEX]]
        assert ids[:2] == ["gpt-6.3-astra", "gpt-6.2-sol"]
        assert all(o.min_cli for o in BUILTIN[CODEX])
        assert "persistent" in BUILTIN[CODEX][0].efforts

    def test_codex_fallback_only_offers_what_the_installed_cli_can_run(self):
        old = [o.id for o in usable_with_cli(BUILTIN[CODEX], "0.160.0")]
        assert "gpt-6.3-astra" not in old and "gpt-6.2-sol" not in old and old[0] == "gpt-6.1-terra"
        assert [o.id for o in usable_with_cli(BUILTIN[CODEX], "codex-cli 0.166.0")][0] == "gpt-6.2-sol"
        assert usable_with_cli(BUILTIN[CODEX], "0.177.3") == list(BUILTIN[CODEX])
        assert usable_with_cli(BUILTIN[CODEX], "") == list(BUILTIN[CODEX]), "版本不知道就全给"


# ── 校验 ─────────────────────────────────────────────


class TestCheck:
    def test_defaults(self):
        assert check_choice(None, "Claude", "", None) == (None, None)

    def test_claude_levels(self):
        assert check_choice(None, "Claude", "sonnet", "XHIGH") == ("sonnet", "xhigh")
        with pytest.raises(ProviderError, match="超高"):
            check_choice(None, "Claude", None, "ultra")

    def test_codex_accepts_its_own_levels(self):
        assert check_choice(CODEX, "Codex (GPT)", "gpt-a", "ultra") == ("gpt-a", "ultra")

    def test_provider_without_effort(self):
        with pytest.raises(ProviderError, match="通义千问 不支持调强度"):
            check_choice("qwen", "通义千问", None, "high")
        assert check_choice("qwen", "通义千问", "qwen3.8-max", None) == ("qwen3.8-max", None)

    def test_bad_model_name(self):
        with pytest.raises(ProviderError):
            check_choice(None, "Claude", "rm -rf /", None)


# ── 列表 ─────────────────────────────────────────────


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TestCatalog:
    async def test_claude_is_builtin_with_task_model_first(self, tmp_path):
        catalog = ModelCatalog(registry(tmp_path), task_model="sonnet")
        body = await catalog.list_models("claude")
        assert body["source"] == "builtin" and body["default_model"] == "sonnet"
        assert body["models"][0]["id"] == "sonnet"
        assert [e["label"] for e in body["models"][0]["efforts"]] == ["低", "中", "高", "极高", "最高"]
        assert body["effort"] is True

    async def test_codex_online_and_cached(self, tmp_path):
        calls = []

        async def fake_list(launch):
            calls.append(launch.model)
            return CODEX_ROWS

        clock = Clock()
        reg = registry(tmp_path, codex_login=FixedLogin("chatgpt"))
        catalog = ModelCatalog(reg, codex_list=fake_list, clock=clock)
        body = await catalog.list_models(CODEX)
        assert body["source"] == "online"
        # 配的默认（gpt-6.2-sol）不在线上列表里：补进去，放第一个
        assert [m["id"] for m in body["models"]] == ["gpt-6.2-sol", "gpt-a"]
        await catalog.list_models(CODEX)
        assert len(calls) == 1
        clock.now += 601
        await catalog.list_models(CODEX)
        assert len(calls) == 2

    async def test_codex_failure_falls_back_to_builtin(self, tmp_path):
        async def broken(launch):
            raise OSError("boom")

        reg = registry(tmp_path, codex_login=FixedLogin("chatgpt"))
        body = await ModelCatalog(reg, codex_list=broken).list_models(CODEX)
        assert body["source"] == "builtin"
        # 配的默认（gpt-6.2-sol）提到第一个，其余按内置表的顺序。
        assert [m["id"] for m in body["models"]] == ["gpt-6.2-sol"] + [
            o.id for o in BUILTIN[CODEX] if o.id != "gpt-6.2-sol"]

    async def test_codex_fallback_follows_the_installed_cli(self, tmp_path):
        """装着的 codex 太老：兜底的列表里不出现它跑不了的新模型。"""
        async def broken(launch):
            raise OSError("boom")

        reg = registry(tmp_path, codex_login=FixedLogin("chatgpt"))
        old = await ModelCatalog(reg, codex_list=broken, codex_version=lambda: "0.160.0").list_models(CODEX)
        ids = [m["id"] for m in old["models"]]
        assert old["source"] == "builtin" and ids[0] == "gpt-6.1-sol"
        assert "gpt-6.3-astra" not in ids and "gpt-6.2-sol" not in ids
        # 默认模型也跟着退：老 CLI 跑不了 gpt-6.2-sol，默认是它跑得了的那个。
        assert old["default_model"] == "gpt-6.1-sol"
        new = await ModelCatalog(reg, codex_list=broken, codex_version=lambda: "0.177.3").list_models(CODEX)
        assert {"gpt-6.3-astra", "gpt-6.2-sol"} <= {m["id"] for m in new["models"]}
        assert new["default_model"] == "gpt-6.2-sol" and new["models"][0]["id"] == "gpt-6.2-sol"

    async def test_codex_online_list_is_what_the_cli_says_even_when_the_cli_is_old(self, tmp_path):
        """在线拿到了就用在线的：老 CLI 给的列表里没有新模型，我们不往里添它跑不了的；只在日志里说一次。"""
        async def fake_list(launch):
            return CODEX_ROWS

        reg = registry(tmp_path, codex_login=FixedLogin("chatgpt"))
        catalog = ModelCatalog(reg, codex_list=fake_list, codex_version=lambda: "0.160.0")
        body = await catalog.list_models(CODEX)
        assert body["source"] == "online" and [m["id"] for m in body["models"]] == ["gpt-6.1-sol", "gpt-a"]
        assert len(catalog._warned) == 1 and "gpt-6.3-astra" in next(iter(catalog._warned))
        catalog.forget(CODEX)
        await catalog.list_models(CODEX)
        assert len(catalog._warned) == 1, "同一件事只说一次"
        quiet = ModelCatalog(reg, codex_list=fake_list, codex_version=lambda: "0.177.3")
        await quiet.list_models(CODEX)
        assert not quiet._warned

    async def test_a_failed_refresh_keeps_the_last_online_list_for_a_while(self, tmp_path):
        state = {"ok": True, "calls": 0}

        async def flaky(launch):
            state["calls"] += 1
            if not state["ok"]:
                raise OSError("offline")
            return CODEX_ROWS

        clock = Clock()
        reg = registry(tmp_path, codex_login=FixedLogin("chatgpt"))
        catalog = ModelCatalog(reg, codex_list=flaky, clock=clock, codex_version=lambda: "")
        assert (await catalog.list_models(CODEX))["source"] == "online"
        state["ok"] = False
        clock.now += CACHE_TTL + 1
        body = await catalog.list_models(CODEX)
        assert body["source"] == "online" and "gpt-a" in [m["id"] for m in body["models"]], "先接着用上一次的"
        assert state["calls"] == 2
        await catalog.list_models(CODEX)
        assert state["calls"] == 2, "失败之后一分钟内不再试"
        clock.now += FAIL_TTL + 1
        await catalog.list_models(CODEX)
        assert state["calls"] == 3
        # 一直拿不到：过了时限就不再拿旧的冒充，退回内置的。
        clock.now += STALE_MAX
        body = await catalog.list_models(CODEX)
        assert body["source"] == "builtin" and "gpt-a" not in [m["id"] for m in body["models"]]
        # 好了之后回到在线的。
        state["ok"] = True
        clock.now += FAIL_TTL + 1
        assert (await catalog.list_models(CODEX))["source"] == "online"

    async def test_failure_without_a_previous_list_retries_after_a_minute(self, tmp_path):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(1)
            return httpx.Response(500 if len(calls) == 1 else 200, json={"data": [{"id": "kimi-new"}]})

        clock = Clock()
        catalog = ModelCatalog(registry(tmp_path, {"kimi": SECRET}), http_transport=httpx.MockTransport(handler), clock=clock)
        assert (await catalog.list_models("kimi"))["source"] == "builtin"
        clock.now += FAIL_TTL - 1
        assert (await catalog.list_models("kimi"))["source"] == "builtin" and len(calls) == 1
        clock.now += 2
        body = await catalog.list_models("kimi")
        assert body["source"] == "online" and [m["id"] for m in body["models"]] == ["kimi-k3[1m]", "kimi-new"]

    async def test_openrouter_online_keeps_the_latest_aliases_first(self, tmp_path):
        def handler(request: httpx.Request) -> httpx.Response:
            assert "sort=newest" in str(request.url)
            return httpx.Response(200, json={"data": [{"id": "vendor/brand-new", "name": "Brand New"}]})

        catalog = ModelCatalog(registry(tmp_path, {"openrouter": SECRET}), http_transport=httpx.MockTransport(handler))
        body = await catalog.list_models("openrouter")
        assert body["source"] == "online"
        assert [m["id"] for m in body["models"]] == [o.id for o in BUILTIN["openrouter"]] + ["vendor/brand-new"]


class TestClaudeAsksTheCli:
    """Claude 的列表问装着的命令行（握手回的 models），但不让这一问卡住手机上的列表。"""

    async def test_without_a_cli_source_nothing_is_started(self, tmp_path):
        catalog = ModelCatalog(registry(tmp_path))
        body = await catalog.list_models("claude", fresh=True)
        assert body["source"] == "builtin" and not catalog._refreshing

    async def test_first_answer_is_the_builtin_list_and_the_next_is_the_clis(self, tmp_path):
        gate = asyncio.Event()
        calls = []

        async def ask():
            calls.append(1)
            await gate.wait()
            return CLAUDE_ROWS

        catalog = ModelCatalog(registry(tmp_path), claude_list=ask)
        first = await catalog.list_models("claude")
        assert first["source"] == "builtin" and first["models"][0]["id"] == "opus", "不等命令行"
        again = await catalog.list_models("claude")
        assert again["source"] == "builtin"
        gate.set()
        await catalog._refreshing["claude"]
        assert len(calls) == 1, "同一时间只问一次"
        body = await catalog.list_models("claude")
        ids = [m["id"] for m in body["models"]]
        assert body["source"] == "online" and ids[:4] == ["opus", "sonnet", "haiku", "fable"]
        assert "sonnet[1m]" in ids and "claude-next-9" in ids and "claude-fable-5-2" in ids and "default" not in ids
        await catalog.list_models("claude")
        assert len(calls) == 1, "缓存着"

    async def test_refresh_waits_for_the_cli(self, tmp_path):
        async def ask():
            return CLAUDE_ROWS

        catalog = ModelCatalog(registry(tmp_path), task_model="sonnet", claude_list=ask)
        body = await catalog.list_models("claude", fresh=True)
        assert body["source"] == "online" and body["default_model"] == "sonnet"
        assert body["models"][0]["id"] == "sonnet", "配的默认还是第一个"

    async def test_cli_failure_is_the_builtin_list_and_is_retried_later(self, tmp_path):
        calls = []

        async def ask():
            calls.append(1)
            raise OSError("claude 起不来")

        clock = Clock()
        catalog = ModelCatalog(registry(tmp_path), claude_list=ask, clock=clock)
        body = await catalog.list_models("claude", fresh=True)
        assert body["source"] == "builtin" and [m["id"] for m in body["models"]] == [o.id for o in BUILTIN["claude"]]
        await catalog.list_models("claude", fresh=True)
        assert len(calls) == 1
        clock.now += FAIL_TTL + 1
        await catalog.list_models("claude", fresh=True)
        assert len(calls) == 2

    async def test_a_cli_that_never_answers_does_not_hang_the_list(self, tmp_path, monkeypatch):
        from task_server import models as models_module

        async def ask():
            await asyncio.sleep(60)

        monkeypatch.setattr(models_module, "CLAUDE_LIST_TIMEOUT", 0.05)
        catalog = ModelCatalog(registry(tmp_path), claude_list=ask)
        body = await asyncio.wait_for(catalog.list_models("claude", fresh=True), timeout=5)
        assert body["source"] == "builtin"

    async def test_an_expired_list_is_served_while_the_cli_is_asked_again(self, tmp_path):
        rows = [list(CLAUDE_ROWS)]

        async def ask():
            return rows[0]

        clock = Clock()
        catalog = ModelCatalog(registry(tmp_path), claude_list=ask, clock=clock)
        await catalog.list_models("claude", fresh=True)
        rows[0] = [{"value": "claude-newer-10", "displayName": "Newer 10"}]
        clock.now += CACHE_TTL + 1
        stale = await catalog.list_models("claude")
        assert "claude-next-9" in [m["id"] for m in stale["models"]], "过期的先顶着"
        await catalog._refreshing["claude"]
        fresh = [m["id"] for m in (await catalog.list_models("claude"))["models"]]
        assert "claude-newer-10" in fresh and "claude-next-9" not in fresh

    async def test_deepseek_online_merges_the_1m_default(self, tmp_path):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["url"] = str(request.url)
            seen["auth"] = request.headers.get("authorization")
            return httpx.Response(200, json={"data": [
                {"id": "deepseek-v4-pro"},
                {"id": "deepseek-flash", "effort": {"supported_levels": ["low", "high", "max"], "default_level": "high"}},
            ]})

        catalog = ModelCatalog(registry(tmp_path, {"deepseek": SECRET}), http_transport=httpx.MockTransport(handler))
        body = await catalog.list_models("deepseek")
        assert seen == {"url": "https://api.deepseek.com/models", "auth": f"Bearer {SECRET}"}
        assert body["source"] == "online"
        ids = [m["id"] for m in body["models"]]
        assert ids == ["deepseek-flash[1m]", "deepseek-v4-pro"]
        assert SECRET not in json.dumps(body)

    async def test_http_error_falls_back(self, tmp_path):
        transport = httpx.MockTransport(lambda request: httpx.Response(401, json={}))
        catalog = ModelCatalog(registry(tmp_path, {"kimi": SECRET}), http_transport=transport)
        body = await catalog.list_models("kimi")
        assert body["source"] == "builtin" and body["models"][0]["id"] == "kimi-k3[1m]"

    async def test_unconfigured_provider_is_builtin_without_a_request(self, tmp_path):
        def handler(request):  # pragma: no cover - 不该发
            raise AssertionError("没 Key 不该去问")

        catalog = ModelCatalog(registry(tmp_path), http_transport=httpx.MockTransport(handler))
        assert (await catalog.list_models("glm"))["source"] == "builtin"

    async def test_qwen_never_goes_online_and_has_no_effort(self, tmp_path):
        def handler(request):  # pragma: no cover
            raise AssertionError("千问没有列模型的接口")

        catalog = ModelCatalog(registry(tmp_path, {"qwen": SECRET}), http_transport=httpx.MockTransport(handler))
        body = await catalog.list_models("qwen")
        assert body["effort"] is False and all(m["efforts"] == [] for m in body["models"])

    async def test_unknown_provider(self, tmp_path):
        with pytest.raises(ProviderError):
            await ModelCatalog(registry(tmp_path)).list_models("nope")


@pytest.mark.skipif(os.name != "nt", reason="要一个真的 claude.exe：借测试环境里 claude-agent-sdk 的 Windows 包带的那份")
async def test_the_real_claude_answers_the_handshake_with_its_models():
    """真的命令行、真的握手（不登录、不发对话请求）：回话里的 ``models`` 是我们解析得了的样子。

    测试机上没有登录。真的 claude 在没登录时握不上手的话，这条记成跳过并写明原因（不算失败）：
    那种情况下线上也只是退回内置的列表。

    真的命令行借的是测试环境里 ``claude-agent-sdk`` 原版包带的那份，当成「用户自己装的」把路径明着给
    （和 ``CLAUDE_BIN`` 一样）。安装包里没有它；这个环境里也没有的话，这条跳过。
    """
    import warnings

    from fakecli import wheel_claude

    from task_server.models import list_claude_models

    exe = wheel_claude()
    if exe is None:
        pytest.skip("这个环境的 claude-agent-sdk 包里没有 claude.exe，没有真的命令行可借")
    try:
        rows = await asyncio.wait_for(list_claude_models(str(exe)), timeout=120)
    except Exception as exc:
        pytest.skip(f"真的 claude 没握上手：{exc.__class__.__name__}: {str(exc)[:300]}")
    options = parse_claude(rows)
    warnings.warn(f"claude 握手回的模型：{[(o.id, o.efforts) for o in options]}", stacklevel=1)
    assert options, f"回话里没有认得的模型：{rows!r}"[:500]
    assert {"opus", "sonnet"} & {o.id for o in options}, [o.id for o in options]


# ── 会话上的胶囊 ─────────────────────────────────────


class TestView:
    def test_default_claude(self):
        view = session_model_view(None, None, None, default_model="opus")
        assert view["model"] == "opus" and view["model_label"] == "Opus" and not view["model_custom"]
        assert view["effort"] is None and view["effort_label"] == "" and view["effort_supported"]

    def test_codex_shows_the_default_effort(self):
        view = session_model_view(CODEX, None, None, default_model="gpt-6.1-sol")
        assert view["model_label"] == "gpt-6.1-sol" and view["effort_label"] == "低"
        view = session_model_view(CODEX, "gpt-6-sol", "high", default_model="gpt-6.1-sol")
        assert view["model_custom"] and view["effort"] == "high" and view["effort_label"] == "高"

    def test_no_effort_provider(self):
        view = session_model_view("qwen", None, None, default_model="qwen3.7-max")
        assert view["effort_supported"] is False and view["effort_label"] == ""


# ── 执行器 ───────────────────────────────────────────


@pytest.fixture
def mexecutor(store, workspace, fake_agent, monkeypatch, tmp_path):
    async def fake_run_task(instruction, policy, **kwargs):
        return await fake_agent.run(instruction, policy, **kwargs)

    monkeypatch.setattr(executor_module, "run_task", fake_run_task)
    return TaskExecutor(
        store,
        allowed_dirs=[workspace],
        timeout_seconds=60,
        auto_mode=AutoMode(),
        plan_mode=PlanMode(),
        permission_timeout=5,
        providers=registry(tmp_path, {"deepseek": SECRET}),
    )


def _task_in(store, workdir, provider=None, model=None, effort=None):
    session = store.create_session(workdir, provider=provider, model=model, effort=effort)
    return store.create(instruction="看一下", workdir=workdir, caller_id="app", session_id=session.id)


class TestExecutor:
    async def test_nothing_chosen_passes_nothing_new(self, mexecutor, store, workdir, fake_agent):
        _task_in(store, workdir)
        await mexecutor.run_once()
        assert fake_agent.calls[-1]["task_model"] == "opus"
        assert fake_agent.calls[-1]["effort"] is None
        assert fake_agent.envs == [None]

    async def test_claude_model_and_effort(self, mexecutor, store, workdir, fake_agent):
        _task_in(store, workdir, model="claude-sonnet-5-5", effort="xhigh")
        await mexecutor.run_once()
        assert fake_agent.calls[-1]["task_model"] == "claude-sonnet-5-5"
        assert fake_agent.calls[-1]["effort"] == "xhigh"

    async def test_third_party_model_switches_main_but_not_small(self, mexecutor, store, workdir, fake_agent):
        _task_in(store, workdir, provider="deepseek", model="deepseek-v4-pro", effort="max")
        await mexecutor.run_once()
        env = fake_agent.envs[-1]
        assert env["ANTHROPIC_MODEL"] == "deepseek-v4-pro"
        assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "deepseek-v4-pro"
        assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "deepseek-flash"
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek-flash"
        assert fake_agent.calls[-1]["task_model"] == "deepseek-v4-pro"
        assert fake_agent.calls[-1]["effort"] == "max"

    async def test_change_applies_to_the_next_turn(self, mexecutor, store, workdir, fake_agent):
        task = _task_in(store, workdir)
        await mexecutor.run_once()
        store.update_session(task.session_id, model="haiku", effort="low")
        store.create(instruction="再来", workdir=workdir, caller_id="app", session_id=task.session_id)
        await mexecutor.run_once()
        assert [c["task_model"] for c in fake_agent.calls] == ["opus", "haiku"]
        assert [c["effort"] for c in fake_agent.calls] == [None, "low"]

    async def test_unknown_model_names_provider_and_model(self, mexecutor, store, workdir, fake_agent):
        fake_agent.result = RunResult(ok=False, error='API Error: 400 {"error":{"message":"Model Not Exist"}}')
        task = _task_in(store, workdir, provider="deepseek", model="deepseek-nope")
        await mexecutor.run_once()
        assert store.get(task.id).error == "DeepSeek 出错了：它不认模型名 deepseek-nope"

    async def test_unknown_claude_model(self, mexecutor, store, workdir, fake_agent):
        fake_agent.result = RunResult(
            ok=False,
            error="There's an issue with the selected model (claude-x). It may not exist or you may not have access to it.",
        )
        task = _task_in(store, workdir, model="claude-x")
        await mexecutor.run_once()
        assert store.get(task.id).error == "Claude 出错了：它不认模型名 claude-x，换一个试试"
        assert store.get(task.id).status is TaskStatus.FAILED

    async def test_codex_gets_model_and_effort(self, store, workspace, workdir, monkeypatch, tmp_path):
        calls = []

        async def fake_codex_run(instruction, policy, **kwargs):
            calls.append(kwargs)
            return RunResult(ok=True, result_text="好了", session_id="thread-1")

        monkeypatch.setattr(codex_runner, "run_task", fake_codex_run)
        ex = TaskExecutor(
            store, allowed_dirs=[workspace], timeout_seconds=60, auto_mode=AutoMode(),
            plan_mode=PlanMode(), permission_timeout=5,
            providers=registry(tmp_path, codex_login=FixedLogin("chatgpt")),
        )
        _task_in(store, workdir, provider=CODEX, model="gpt-6-sol", effort="ultra")
        await ex.run_once()
        assert calls[-1]["task_model"] == "gpt-6-sol" and calls[-1]["effort"] == "ultra"
        assert calls[-1]["launch"].model == "gpt-6-sol"

    def test_payload_carries_the_chip(self, mexecutor, store, workdir):
        view = mexecutor.session_payload(store.create_session(workdir, provider="deepseek", effort="max"))
        assert view["model"] == "deepseek-flash[1m]" and view["model_label"] == "DeepSeek Flash"
        assert view["effort"] == "max" and view["effort_label"] == "最高"


# ── runner：Claude 那条路的 options ─────────────────


class TestClaudeOptions:
    async def _options(self, monkeypatch, policy, **kwargs):
        captured = {}

        class Boom(Exception):
            pass

        class FakeClient:
            def __init__(self, options):
                captured["options"] = options
                raise Boom

        import claude_agent_sdk

        monkeypatch.setattr(claude_agent_sdk, "ClaudeSDKClient", FakeClient)

        async def decide(request):  # pragma: no cover
            raise AssertionError

        # runner 把什么错都收成一次失败：这里只要它把 options 交出来
        await runner_module.run_task("hi", policy, decide=decide, claude_bin=sys.executable, **kwargs)
        return captured["options"]

    async def test_effort_goes_to_flag_and_env(self, monkeypatch, workdir):
        from task_server.policy import ExecutionPolicy

        policy = ExecutionPolicy(workdir=workdir, allowed_dirs=(workdir,))
        options = await self._options(monkeypatch, policy, task_model="sonnet", effort="high")
        assert options.effort == "high" and options.model == "sonnet"
        assert options.env == {"CLAUDE_CODE_EFFORT_LEVEL": "high"}

    async def test_no_effort_no_env(self, monkeypatch, workdir):
        from task_server.policy import ExecutionPolicy

        policy = ExecutionPolicy(workdir=workdir, allowed_dirs=(workdir,))
        options = await self._options(monkeypatch, policy, task_model="opus")
        assert options.effort is None and options.env == {}

    async def test_effort_merges_into_provider_env(self, monkeypatch, workdir):
        from task_server.policy import ExecutionPolicy

        policy = ExecutionPolicy(workdir=workdir, allowed_dirs=(workdir,))
        options = await self._options(
            monkeypatch, policy, task_model="glm-5.2", effort="max", env={"ANTHROPIC_MODEL": "glm-5.2"}
        )
        assert options.env == {"ANTHROPIC_MODEL": "glm-5.2", "CLAUDE_CODE_EFFORT_LEVEL": "max"}


# ── HTTP ─────────────────────────────────────────────


@pytest.fixture
def mclient(store, mexecutor, workspace, monkeypatch):
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    active = ActiveProject()
    active.set(str(workspace))

    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(mexecutor, "run_forever", idle)
    with TestClient(create_app(store, mexecutor, active)) as c:
        yield c


class TestApi:
    def test_create_with_model_and_effort(self, mclient):
        view = mclient.post("/sessions", json={"model": "sonnet", "effort": "high"}).json()
        assert view["model"] == "sonnet" and view["model_custom"] and view["effort_label"] == "高"

    def test_create_refuses_effort_on_a_provider_without_it(self, mclient, mexecutor):
        mexecutor.providers._keys.keys["qwen"] = SECRET
        response = mclient.post("/sessions", json={"provider": "qwen", "effort": "high"})
        assert response.status_code == 422 and "不支持调强度" in response.json()["detail"]

    def test_change_in_session(self, mclient):
        sid = mclient.post("/sessions", json={}).json()["id"]
        view = mclient.put(f"/sessions/{sid}/model", json={"model": "haiku", "effort": "low"}).json()
        assert view["model"] == "haiku" and view["effort"] == "low"
        view = mclient.put(f"/sessions/{sid}/model", json={"model": "", "effort": None}).json()
        assert view["model"] == "opus" and not view["model_custom"] and view["effort"] is None
        assert mclient.put(f"/sessions/{sid}/model", json={"effort": "ultra"}).status_code == 422
        assert mclient.put("/sessions/nope/model", json={}).status_code == 404

    def test_models_endpoint(self, mclient):
        body = mclient.get("/providers/claude/models").json()
        assert body["default_model"] == "opus" and body["models"][0]["id"] == "opus"
        assert mclient.get("/providers/nope/models").status_code == 404

    def test_health_advertises_it(self, mclient):
        assert "session_model" in mclient.get("/health").json()["capabilities"]


# ── 存储 ─────────────────────────────────────────────


def test_old_db_gets_model_columns(tmp_path):
    path = tmp_path / "tasks.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', workdir TEXT NOT NULL,
            claude_session_id TEXT, status TEXT NOT NULL DEFAULT 'idle',
            created_at TEXT NOT NULL, last_active_at TEXT NOT NULL,
            archived_at TEXT, pinned_at TEXT, provider TEXT, title_source TEXT
        );
        INSERT INTO sessions (id, title, workdir, created_at, last_active_at)
        VALUES ('old1', '老会话', '/tmp', '2026-10-01T00:00:00', '2026-10-01T00:00:00');
        """
    )
    conn.commit()
    conn.close()
    store = TaskStore(path)
    old = store.get_session("old1")
    assert old.model is None and old.effort is None
    assert store.update_session("old1", model="sonnet", effort="max").effort == "max"
    store.close()
    TaskStore(path).close()
