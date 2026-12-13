# SPDX-License-Identifier: AGPL-3.0-only
"""多接口（2026-11-05，docs/2026-11-05-多接口.md）。

钉住几件事：

- Claude（含老会话）那条路**什么都不多传**：没有 env，模型还是 TASK_MODEL；
- 第三方接口的 env 把 ANTHROPIC_API_KEY 置空、把所有模型别名都指到那家；
- Key 不出现在任何 HTTP 响应、任何 repr 里；
- 会话建的时候钉死接口，旧库补列后 = Claude；
- 看不了图的接口：上传就拒（中文），执行时兜底把图摘掉并告诉模型；
- 第三方出错时，任务的报错说清是哪家、为什么。
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat

import httpx
import pytest
from fastapi.testclient import TestClient

from task_server import executor as executor_module
from task_server.api import ActiveProject, create_app
from task_server.executor import NO_VISION_PREFACE, TaskExecutor
from task_server.providers import (
    CLAUDE,
    KeychainKeys,
    MemoryKeys,
    PRESETS,
    ProviderError,
    ProviderRegistry,
    build_env,
    describe_failure,
    explain_failure,
    probe,
)
from task_server.runner import RunResult
from task_server.runtime_state import AutoMode, PlanMode
from task_server.store import TaskStatus, TaskStore, session_view

SECRET = "sk-test-0123456789abcdef"


def registry(tmp_path, keys=None, **kwargs) -> ProviderRegistry:
    return ProviderRegistry(tmp_path / "providers.json", MemoryKeys(keys), **kwargs)


# ── 预设与 env ────────────────────────────────────────


class TestPresets:
    def test_claude_is_first_and_needs_no_key(self):
        assert PRESETS[0].id == CLAUDE
        assert not PRESETS[0].needs_key

    def test_every_third_party_preset_has_url_and_model(self):
        for p in PRESETS:
            # Codex（2026-11-14）不是 Anthropic 兼容接口，没有地址。
            if p.id in (CLAUDE, "custom") or p.kind != "claude_code":
                continue
            assert p.base_url.startswith("https://"), p.id
            assert p.model, p.id

    def test_env_blanks_the_real_anthropic_key(self):
        env = build_env("https://api.deepseek.com/anthropic", SECRET, "deepseek-flash[1m]", "deepseek-flash")
        assert env["ANTHROPIC_API_KEY"] == ""
        assert env["ANTHROPIC_AUTH_TOKEN"] == SECRET
        assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"

    def test_env_points_every_model_alias_at_the_provider(self):
        env = build_env("https://x.example/anthropic", SECRET, "big", "small")
        for name in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_FABLE_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL",
        ):
            assert env[name] == "big", name
        assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "small"
        assert env["ANTHROPIC_SMALL_FAST_MODEL"] == "small"
        assert not any("claude-" in v for v in env.values())


# ── 配置 ─────────────────────────────────────────────


class TestRegistry:
    def test_fresh_registry_only_has_claude(self, tmp_path):
        reg = registry(tmp_path)
        assert reg.default_id == CLAUDE
        assert [p.id for p in reg.available()] == [CLAUDE]
        assert not reg.get("deepseek").configured

    def test_a_key_makes_it_available(self, tmp_path):
        reg = registry(tmp_path, {"deepseek": SECRET})
        assert [p.id for p in reg.available()] == [CLAUDE, "deepseek"]

    def test_claude_launch_is_none(self, tmp_path):
        assert registry(tmp_path).launch(None) is None
        assert registry(tmp_path).launch(CLAUDE) is None

    def test_launch_carries_env_and_model(self, tmp_path):
        launch = registry(tmp_path, {"kimi": SECRET}).launch("kimi")
        assert launch is not None
        assert launch.model == "kimi-k3[1m]"
        assert launch.env["ANTHROPIC_BASE_URL"] == "https://api.moonshot.cn/anthropic"
        assert SECRET not in repr(launch)

    def test_launch_without_key_says_where_to_fill_it(self, tmp_path):
        with pytest.raises(ProviderError, match="Key 没填.*AI 接口"):
            registry(tmp_path).launch("deepseek")

    def test_model_override_persists_and_small_model_follows(self, tmp_path):
        reg = registry(tmp_path, {"deepseek": SECRET})
        reg.update("deepseek", model="deepseek-v4-pro")
        again = registry(tmp_path, {"deepseek": SECRET})
        p = again.get("deepseek")
        assert p.model == "deepseek-v4-pro"
        assert p.small_model == "deepseek-v4-pro"
        assert p.preset_model == "deepseek-flash[1m]"
        # 写回出厂那个 = 清掉覆盖
        again.update("deepseek", model="")
        assert again.get("deepseek").model == "deepseek-flash[1m]"

    def test_the_file_never_holds_a_key(self, tmp_path):
        reg = registry(tmp_path, {"deepseek": SECRET})
        reg.update("deepseek", model="deepseek-v4-pro")
        reg.set_default("deepseek")
        assert SECRET not in (tmp_path / "providers.json").read_text(encoding="utf-8")

    def test_bad_model_name_is_refused(self, tmp_path):
        with pytest.raises(ProviderError, match="模型名"):
            registry(tmp_path).update("deepseek", model="a b; rm -rf")

    def test_custom_needs_an_https_url(self, tmp_path):
        reg = registry(tmp_path, {"custom": SECRET})
        assert not reg.get("custom").configured
        with pytest.raises(ProviderError, match="https"):
            reg.update("custom", base_url="http://evil.example/anthropic")
        reg.update("custom", base_url="https://gw.example/anthropic/", model="m1", name="公司网关")
        p = reg.get("custom")
        assert p.configured and p.base_url == "https://gw.example/anthropic"
        assert reg.name_of("custom") == "公司网关"

    def test_local_http_is_allowed_for_custom(self, tmp_path):
        reg = registry(tmp_path)
        reg.update("custom", base_url="http://127.0.0.1:4000", model="m1")
        assert reg.get("custom").base_url == "http://127.0.0.1:4000"

    def test_only_custom_changes_url_and_vision(self, tmp_path):
        reg = registry(tmp_path)
        with pytest.raises(ProviderError):
            reg.update("deepseek", base_url="https://x.example")
        with pytest.raises(ProviderError):
            reg.update("glm", vision=True)

    def test_default_needs_a_key_and_falls_back(self, tmp_path):
        keys = MemoryKeys({"glm": SECRET})
        reg = ProviderRegistry(tmp_path / "providers.json", keys, clock=lambda: 0.0)
        with pytest.raises(ProviderError):
            reg.set_default("deepseek")
        reg.set_default("glm")
        assert reg.default_id == "glm"
        # Key 后来在钥匙串里被删了：默认退回 Claude，不让新会话建在一家用不了的接口上
        keys.keys.clear()
        reg.forget_key_cache()
        assert reg.default_id == CLAUDE

    def test_new_session_resolution(self, tmp_path):
        reg = registry(tmp_path, {"deepseek": SECRET})
        assert reg.resolve_for_new_session(None) is None  # Claude 存 NULL
        assert reg.resolve_for_new_session("deepseek") == "deepseek"
        reg.set_default("deepseek")
        assert reg.resolve_for_new_session("") == "deepseek"
        assert reg.resolve_for_new_session("claude") is None
        with pytest.raises(ProviderError, match="还没填好"):
            reg.resolve_for_new_session("kimi")
        with pytest.raises(ProviderError, match="没有叫"):
            reg.resolve_for_new_session("nope")

    def test_presence_is_cached_briefly(self, tmp_path):
        now = [0.0]
        keys = MemoryKeys({"deepseek": SECRET})
        reg = ProviderRegistry(None, keys, clock=lambda: now[0])
        reg.available()
        # 每家要 Key 的问一次（自定义没地址，不问）；Codex 没本机登录时也问一次它的可选 Key。
        first = keys.reads
        assert first == 7
        reg.available()
        assert keys.reads == first
        now[0] = 10.0
        reg.available()
        assert keys.reads == 2 * first

    def test_corrupt_file_falls_back_to_presets(self, tmp_path):
        (tmp_path / "providers.json").write_text("{nope", encoding="utf-8")
        assert registry(tmp_path).default_id == CLAUDE


@pytest.mark.skipif(
    os.name == "nt",
    reason="macOS 登录钥匙串（/usr/bin/security）的那条路，用 /bin/sh 脚本当假的 security；"
    "Windows 上 Key 在凭据管理器里，见 test_wincred.py",
)
class TestKeychain:
    def _fake_security(self, tmp_path, *, exit_code=0, out=SECRET):
        log = tmp_path / "argv.txt"
        script = tmp_path / "security"
        script.write_text(
            f"#!/bin/sh\necho \"$@\" >> {log}\nprintf '%s\\n' '{out}'\nexit {exit_code}\n",
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        return KeychainKeys(binary=str(script)), log

    def test_reads_the_key_from_stdout(self, tmp_path):
        keys, log = self._fake_security(tmp_path)
        assert keys.read("deepseek") == SECRET
        argv = log.read_text(encoding="utf-8")
        assert "find-generic-password -s speech2agent.provider -a deepseek -w" in argv
        assert SECRET not in argv

    def test_exists_does_not_ask_for_the_secret(self, tmp_path):
        keys, log = self._fake_security(tmp_path)
        assert keys.exists("kimi")
        assert "-w" not in log.read_text(encoding="utf-8").split()

    def test_missing_item(self, tmp_path):
        keys, _ = self._fake_security(tmp_path, exit_code=44, out="")
        assert keys.read("kimi") is None
        assert not keys.exists("kimi")

    def test_missing_binary_is_just_no_key(self, tmp_path):
        assert KeychainKeys(binary=str(tmp_path / "nope")).read("kimi") is None


# ── 报错说人话 ───────────────────────────────────────


class TestFailures:
    @pytest.mark.parametrize(
        ("raw", "reason"),
        [
            ('API Error: 401 {"error":{"message":"Authentication Fails"}}', "Key 不对"),
            ("API Error: 402 Insufficient Balance", "余额不足"),
            ("model_not_found: The model `x` does not exist", "不认这个模型名"),
            ("429 Too Many Requests", "限流"),
            ("Connection error: getaddrinfo ENOTFOUND", "连不上"),
        ],
    )
    def test_common_errors(self, raw, reason):
        assert reason in (explain_failure(raw) or "")

    def test_names_the_provider_and_model(self, tmp_path):
        p = registry(tmp_path, {"deepseek": SECRET}).get("deepseek")
        text = describe_failure(p, "404 model not found")
        assert text == "DeepSeek 出错了：它不认模型名 deepseek-flash[1m]"

    def test_unknown_error_keeps_the_original(self, tmp_path):
        p = registry(tmp_path).get("glm")
        assert describe_failure(p, "weird thing").startswith("智谱 GLM 出错了：weird thing")


class TestProbe:
    async def _probe(self, tmp_path, handler, pid="deepseek"):
        reg = registry(tmp_path, {pid: SECRET})
        seen = []

        def record(request: httpx.Request):
            seen.append(request)
            return handler(request)

        ok, message = await probe(reg, pid, transport=httpx.MockTransport(record))
        return ok, message, seen

    async def test_ok(self, tmp_path):
        ok, message, seen = await self._probe(tmp_path, lambda r: httpx.Response(200, json={}))
        assert ok and message.startswith("通")
        request = seen[0]
        assert str(request.url) == "https://api.deepseek.com/anthropic/v1/messages"
        body = json.loads(request.content)
        # [1m] 是 claude CLI 自己的后缀，直连接口时去掉
        assert body["model"] == "deepseek-flash" and body["max_tokens"] == 1
        assert request.headers["authorization"] == f"Bearer {SECRET}"

    async def test_bad_key(self, tmp_path):
        ok, message, _ = await self._probe(
            tmp_path, lambda r: httpx.Response(401, json={"error": {"message": "invalid api key"}})
        )
        assert not ok and message == "不通：Key 不对或者已经失效"
        assert SECRET not in message

    async def test_unreachable(self, tmp_path):
        def boom(request):
            raise httpx.ConnectError("nope")

        ok, message, _ = await self._probe(tmp_path, boom)
        assert not ok and "连不上 api.deepseek.com" in message

    async def test_no_key(self, tmp_path):
        ok, message = await probe(registry(tmp_path), "kimi")
        assert not ok and "Key 没填" in message


# ── 存储 ─────────────────────────────────────────────


class TestStore:
    def test_old_db_gets_the_column_and_means_claude(self, tmp_path):
        path = tmp_path / "tasks.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', workdir TEXT NOT NULL,
                claude_session_id TEXT, status TEXT NOT NULL DEFAULT 'idle',
                created_at TEXT NOT NULL, last_active_at TEXT NOT NULL,
                archived_at TEXT, pinned_at TEXT
            );
            INSERT INTO sessions (id, title, workdir, created_at, last_active_at)
            VALUES ('old1', '老会话', '/tmp', '2026-10-01T00:00:00', '2026-10-01T00:00:00');
            """
        )
        conn.commit()
        conn.close()
        store = TaskStore(path)
        old = store.get_session("old1")
        assert old.provider is None
        view = session_view(old)
        assert view["provider"] == "claude" and view["provider_name"] == "Claude"
        fresh = store.create_session("/tmp", provider="kimi")
        assert store.get_session(fresh.id).provider == "kimi"
        store.close()
        # 再开一次不会重复补列
        TaskStore(path).close()


# ── 执行器 ───────────────────────────────────────────


@pytest.fixture
def keys():
    return MemoryKeys({"deepseek": SECRET, "glm": SECRET})


@pytest.fixture
def pexecutor(store, workspace, fake_agent, monkeypatch, keys, tmp_path):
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
        providers=ProviderRegistry(tmp_path / "providers.json", keys),
    )


def _task_in(store, workdir, provider):
    session = store.create_session(workdir, provider=provider)
    return store.create(
        instruction="改一下 README", workdir=workdir, caller_id="app", session_id=session.id
    )


class TestExecutor:
    async def test_claude_session_passes_nothing_new(self, pexecutor, store, workdir, fake_agent):
        _task_in(store, workdir, None)
        await pexecutor.run_once()
        assert fake_agent.envs == [None]
        assert fake_agent.calls[-1]["task_model"] == "opus"

    async def test_third_party_session_gets_env_and_model(self, pexecutor, store, workdir, fake_agent):
        task = _task_in(store, workdir, "deepseek")
        await pexecutor.run_once()
        env = fake_agent.envs[-1]
        assert env["ANTHROPIC_BASE_URL"] == "https://api.deepseek.com/anthropic"
        assert env["ANTHROPIC_AUTH_TOKEN"] == SECRET
        assert fake_agent.calls[-1]["task_model"] == "deepseek-flash[1m]"
        assert store.get(task.id).status is TaskStatus.DONE

    async def test_missing_key_fails_before_the_model(self, pexecutor, store, workdir, fake_agent):
        task = _task_in(store, workdir, "kimi")
        await pexecutor.run_once()
        failed = store.get(task.id)
        assert failed.status is TaskStatus.FAILED
        assert "Kimi 的 Key 没填" in failed.error
        assert fake_agent.runs == 0

    async def test_provider_failure_is_explained(self, pexecutor, store, workdir, fake_agent):
        fake_agent.result = RunResult(ok=False, error='API Error: 402 {"error":"Insufficient Balance"}')
        task = _task_in(store, workdir, "deepseek")
        await pexecutor.run_once()
        failed = store.get(task.id)
        assert failed.error == "DeepSeek 出错了：余额不足或额度用完了"
        assert "DeepSeek" in failed.announcement

    async def test_claude_failure_is_untouched(self, pexecutor, store, workdir, fake_agent):
        fake_agent.result = RunResult(ok=False, error="claude 崩了")
        task = _task_in(store, workdir, None)
        await pexecutor.run_once()
        assert store.get(task.id).error == "claude 崩了"

    async def test_images_are_dropped_for_a_blind_provider(self, pexecutor, store, workdir, fake_agent):
        task = _task_in(store, workdir, "glm")
        store.add_pending_image(task.session_id, "img1", 10, 10, 100)
        store.attach_pending_images(task.session_id, task.id)
        await pexecutor.run_once()
        assert fake_agent.images[-1] is None
        assert fake_agent.prefaces[-1] == NO_VISION_PREFACE.format(count=1, name="智谱 GLM")

    async def test_images_go_through_for_a_seeing_provider(self, pexecutor, store, workdir, fake_agent):
        task = _task_in(store, workdir, "deepseek")
        store.add_pending_image(task.session_id, "img1", 10, 10, 100)
        store.attach_pending_images(task.session_id, task.id)
        await pexecutor.run_once()
        assert [i.id for i in fake_agent.images[-1]] == ["img1"]

    def test_session_payload_names_the_provider(self, pexecutor, store, workdir):
        view = pexecutor.session_payload(store.create_session(workdir, provider="glm"))
        assert view["provider"] == "glm" and view["provider_name"] == "智谱 GLM"


# ── HTTP ─────────────────────────────────────────────


@pytest.fixture
def pclient(store, pexecutor, workspace, monkeypatch):
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    active = ActiveProject()
    active.set(str(workspace))

    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(pexecutor, "run_forever", idle)
    with TestClient(create_app(store, pexecutor, active)) as c:
        yield c


class TestApi:
    def test_listing_never_contains_a_key(self, pclient):
        body = pclient.get("/providers").json()
        assert SECRET not in json.dumps(body)
        rows = {p["id"]: p for p in body["providers"]}
        assert rows["deepseek"]["configured"] and not rows["kimi"]["configured"]
        assert body["default"] == "claude"

    def test_available_listing_is_names_only(self, pclient):
        body = pclient.get("/providers?available=true").json()
        assert [p["id"] for p in body["providers"]] == ["claude", "deepseek", "glm"]
        assert set(body["providers"][1]) == {"id", "name", "vision"}

    def test_create_session_pins_the_provider(self, pclient):
        view = pclient.post("/sessions", json={"provider": "deepseek"}).json()
        assert view["provider"] == "deepseek" and view["provider_name"] == "DeepSeek"
        assert pclient.post("/sessions", json={}).json()["provider"] == "claude"

    def test_create_session_uses_the_default(self, pclient):
        assert pclient.post("/providers/default", json={"provider": "glm"}).status_code == 200
        assert pclient.post("/sessions", json={}).json()["provider"] == "glm"

    def test_unconfigured_provider_is_422_in_chinese(self, pclient):
        response = pclient.post("/sessions", json={"provider": "kimi"})
        assert response.status_code == 422
        assert "Kimi 还没填好 Key" in response.json()["detail"]

    def test_update_model(self, pclient):
        body = pclient.put("/providers/deepseek", json={"model": "deepseek-v4-pro"}).json()
        rows = {p["id"]: p for p in body["providers"]}
        assert rows["deepseek"]["model"] == "deepseek-v4-pro"
        bad = pclient.put("/providers/deepseek", json={"model": "x y"})
        assert bad.status_code == 422

    def test_blind_provider_refuses_images(self, pclient):
        sid = pclient.post("/sessions", json={"provider": "glm"}).json()["id"]
        response = pclient.post(
            f"/sessions/{sid}/images", json={"data": "x", "thumb": "x", "width": 10, "height": 10}
        )
        assert response.status_code == 422
        assert "智谱 GLM，它看不了图片" in response.json()["detail"]

    def test_test_endpoint_for_claude(self, pclient):
        body = pclient.post("/providers/claude/test").json()
        assert body["ok"] is True

    def test_test_endpoint_unknown(self, pclient):
        assert pclient.post("/providers/nope/test").status_code == 404

    def test_health_advertises_providers(self, pclient):
        assert "providers" in pclient.get("/health").json()["capabilities"]


# ── Codex 的默认模型（2026-12-13）：gpt-6.2-sol；装着的 CLI 太老就退到它跑得了的 ──────────


class TestCodexDefaultModel:
    def _registry(self, tmp_path, version: str | None):
        from test_codex_runner import FixedLogin

        reg = ProviderRegistry(tmp_path / "providers.json", MemoryKeys(), codex_login=FixedLogin("chatgpt"))
        if version is not None:
            reg.codex_version = lambda: version
        return reg

    def test_an_up_to_date_cli_gets_the_new_default(self, tmp_path):
        from task_server.providers import CODEX

        for version in ("0.166.0", "0.177.3", "codex-cli 0.180.1"):
            reg = self._registry(tmp_path, version)
            assert reg.model_of(CODEX) == "gpt-6.2-sol"
            assert reg.get(CODEX).model == "gpt-6.2-sol" and reg.launch(CODEX).model == "gpt-6.2-sol"
            assert reg.get(CODEX).view()["preset_model"] == "gpt-6.2-sol"

    def test_an_unknown_version_keeps_the_factory_default(self, tmp_path):
        from task_server.providers import CODEX

        assert self._registry(tmp_path, None).model_of(CODEX) == "gpt-6.2-sol"
        assert self._registry(tmp_path, "").model_of(CODEX) == "gpt-6.2-sol"

    @pytest.mark.parametrize("version,expected", [
        ("0.165.9", "gpt-6.1-sol"),     # 差一点不够 0.166.0：同一档里它跑得了的最新那个
        ("0.160.0", "gpt-6.1-sol"),
        ("0.153.0", "gpt-6.1-sol"),
        ("0.150.0", "gpt-5.6-luna"),    # 老到 -sol 一个都跑不了：表里第一个它跑得了的
    ])
    def test_a_cli_that_is_too_old_falls_back_to_what_it_can_run(self, tmp_path, version, expected):
        from task_server.models import BUILTIN, usable_with_cli
        from task_server.providers import CODEX

        reg = self._registry(tmp_path, version)
        assert reg.model_of(CODEX) == expected
        assert reg.launch(CODEX).model == expected and reg.get(CODEX).view()["preset_model"] == expected
        assert expected in {o.id for o in usable_with_cli(BUILTIN[CODEX], version)}

    def test_a_saved_model_is_never_changed(self, tmp_path):
        """用户存过的模型不动：不管是老默认、新模型，还是装着的 CLI 跑不了的。"""
        from task_server.providers import CODEX

        for saved in ("gpt-6.1-sol", "gpt-6-luna", "gpt-6.3-astra", "my-own-model"):
            for version in ("0.150.0", "0.160.0", "0.177.3", None):
                reg = self._registry(tmp_path, version)
                reg.update(CODEX, model=saved)
                again = self._registry(tmp_path, version)        # 重启之后从 providers.json 读回来
                assert again.model_of(CODEX) == saved and again.launch(CODEX).model == saved, (saved, version)
                reg.update(CODEX, model="")                      # 清掉：回到默认

    def test_a_file_saved_before_the_change_keeps_its_model(self, tmp_path):
        """升级前的 providers.json 里存着 gpt-6.1-sol 的（当时它不是默认、是用户选的）：照旧用它。"""
        import json

        from task_server.providers import CODEX

        (tmp_path / "providers.json").write_text(
            json.dumps({"default": "codex", "providers": {"codex": {"model": "gpt-6.1-sol"}}}), encoding="utf-8")
        assert self._registry(tmp_path, "0.177.3").model_of(CODEX) == "gpt-6.1-sol"

    def test_other_providers_are_untouched(self, tmp_path):
        reg = self._registry(tmp_path, "0.150.0")
        assert reg.model_of("deepseek") == "deepseek-flash[1m]" and reg.model_of("minimax") == "MiniMax-M3.1-Flash[1m]"

    def test_saving_the_fallback_model_on_an_old_cli_pins_it(self, tmp_path):
        """老 CLI 上把 gpt-6.1-sol 明确存下来的人，升级 CLI 之后还是 gpt-6.1-sol。"""
        from task_server.providers import CODEX

        self._registry(tmp_path, "0.160.0").update(CODEX, model="gpt-6.1-sol")
        assert self._registry(tmp_path, "0.177.3").model_of(CODEX) == "gpt-6.1-sol"
