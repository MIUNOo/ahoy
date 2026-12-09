# SPDX-License-Identifier: AGPL-3.0-only
"""本机登录的一键「连接」（2026-11-15，local_cli.py）。

钉住几件事：

- 不配 ``CLAUDE_BIN`` / ``CODEX_BIN`` 也找得到：PATH → Homebrew → ~/.local/bin → npm 全局 →
  nvm（新版本优先）→ 桌面 App 自带的；配了路径就只认它，不在就报错；
- 找到的缓存住，「重新检测」才重找；没找到的不缓存（刚装上就该找得到）；
- 登录状态只看 ``claude auth status --json`` / ``codex login status`` 的结论；
- 「连接」起的登录进程：成功 / 失败 / 超时 / 取消都有一句中文，stdin 一直开着，
  报错里不带长串（像 token 的东西）；
- HTTP：``GET /providers`` 里 claude / codex 带 ``local``，``POST/DELETE /providers/{id}/login``、
  ``POST /providers/redetect``；要 Key 的那几家没有「连接」。
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from task_server import local_cli
from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor
from task_server.local_cli import (
    CANCELLED,
    CONNECTED,
    FAILED,
    LOGGED_OUT,
    MISSING,
    RUNNING,
    SUCCEEDED,
    UNKNOWN,
    AuthStatus,
    ClaudeAuth,
    CliNotFound,
    Found,
    LocalAgents,
    Locator,
    LoginFlow,
    cli_path_env,
    codex_status,
    discover,
    explain_login_failure,
    parse_claude_status,
)
from task_server.providers import MemoryKeys, ProviderRegistry, probe
from task_server.runtime_state import AutoMode, PlanMode


# 这个文件里的假命令行是 /bin/sh 脚本、不带后缀、按 macOS / Linux 的目录布局摆的。
posix_only = pytest.mark.skipif(
    os.name == "nt",
    reason="用 /bin/sh 脚本和 POSIX 的目录布局造假命令行；Windows 上的同类场景在 test_local_cli_crossplatform.py",
)


def exe(path: Path, body: str = "#!/bin/sh\necho 1.2.3\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def find(name, home, configured=None, *, path="", system_dirs=(), npm_bin=None, apps=()):
    return discover(
        name, configured, env={"PATH": path}, home=home, npm_bin=npm_bin,
        auto_npm=False, apps=apps, system_dirs=system_dirs,
    )


# ── 找命令行 ─────────────────────────────────────────


class TestDiscover:
    def test_nothing_anywhere(self, tmp_path):
        assert find("codex", tmp_path) is None

    @posix_only
    def test_path_wins(self, tmp_path):
        on_path = exe(tmp_path / "p" / "codex")
        exe(tmp_path / "brew" / "codex")
        hit = find("codex", tmp_path, path=str(on_path.parent), system_dirs=[str(tmp_path / "brew")])
        assert hit == Found(str(on_path), "PATH")

    @posix_only
    def test_homebrew_before_home_dirs(self, tmp_path):
        brew = exe(tmp_path / "brew" / "claude")
        exe(tmp_path / ".local" / "bin" / "claude")
        assert find("claude", tmp_path, system_dirs=[str(brew.parent)]).path == str(brew)

    @posix_only
    @pytest.mark.parametrize("sub", [".local/bin", ".npm-global/bin", ".volta/bin", ".bun/bin"])
    def test_home_dirs(self, tmp_path, sub):
        target = exe(tmp_path / sub / "codex")
        assert find("codex", tmp_path).path == str(target)

    def test_non_executable_is_skipped(self, tmp_path):
        p = tmp_path / ".local" / "bin" / "codex"
        p.parent.mkdir(parents=True)
        p.write_text("not a program")
        assert find("codex", tmp_path) is None

    @posix_only
    def test_npm_global_prefix(self, tmp_path):
        target = exe(tmp_path / "npmprefix" / "bin" / "codex")
        hit = find("codex", tmp_path, npm_bin=str(target.parent))
        assert hit.path == str(target) and hit.source == "npm 全局"

    @posix_only
    def test_npm_prefix_from_env(self, tmp_path):
        assert local_cli.npm_global_bin({"NPM_CONFIG_PREFIX": "/x/y"}, tmp_path) == "/x/y/bin"

    @posix_only
    def test_claude_local_install(self, tmp_path):
        target = exe(tmp_path / ".claude" / "local" / "claude")
        assert find("claude", tmp_path).path == str(target)
        # codex 不看 ~/.claude/local
        exe(tmp_path / ".claude" / "local" / "codex")
        assert find("codex", tmp_path) is None

    @posix_only
    def test_nvm_newest_version_first(self, tmp_path):
        nvm = tmp_path / ".nvm" / "versions" / "node"
        exe(nvm / "v9.11.0" / "bin" / "codex")
        newest = exe(nvm / "v22.3.0" / "bin" / "codex")
        exe(nvm / "v18.20.1" / "bin" / "codex")
        assert find("codex", tmp_path).path == str(newest)

    @posix_only
    def test_claude_desktop_bundle_newest(self, tmp_path):
        root = tmp_path / "Library" / "Application Support" / "Claude" / "claude-code"
        exe(root / "2.1.9" / "aaa" / "claude.app" / "Contents" / "MacOS" / "claude")
        newest = exe(root / "2.1.325" / "bbb" / "claude.app" / "Contents" / "MacOS" / "claude")
        hit = find("claude", tmp_path)
        assert hit.path == str(newest) and "桌面版" in hit.source

    @posix_only
    def test_codex_app_bundle(self, tmp_path):
        apps = tmp_path / "Applications"
        target = exe(apps / "Codex.app" / "Contents" / "Resources" / "codex")
        assert find("codex", tmp_path, apps=[apps]).path == str(target)

    def test_configured_path_is_the_only_answer(self, tmp_path):
        mine = exe(tmp_path / "mine" / "codex")
        exe(tmp_path / ".local" / "bin" / "codex")
        assert find("codex", tmp_path, str(mine)) == Found(str(mine), "CODEX_BIN")

    def test_configured_path_missing_raises(self, tmp_path):
        exe(tmp_path / ".local" / "bin" / "claude")
        with pytest.raises(CliNotFound, match="CLAUDE_BIN"):
            find("claude", tmp_path, str(tmp_path / "nope" / "claude"))

    @posix_only
    def test_configured_bare_name(self, tmp_path):
        target = exe(tmp_path / ".local" / "bin" / "claude-beta")
        assert find("claude", tmp_path, "claude-beta").path == str(target)
        assert find("claude", tmp_path, "claude-nope") is None

    @posix_only
    def test_path_env_puts_binary_dir_first(self, tmp_path):
        real = exe(tmp_path / "node" / "bin" / "codex.js")
        link = tmp_path / "bin" / "codex"
        link.parent.mkdir()
        link.symlink_to(real)
        parts = cli_path_env(str(link), "/a:/usr/bin").split(":")
        assert parts[:3] == [str(link.parent), str(real.parent), "/a"]
        assert "/usr/bin" in parts and parts.count("/usr/bin") == 1


class TestLocator:
    def test_caches_hits_and_reads_version_once(self, tmp_path):
        target = exe(tmp_path / "codex")
        calls = []

        def finder(name, configured):
            calls.append(name)
            return Found(str(target), "PATH")

        loc = Locator(finder=finder, versioner=lambda p: "0.160.0")
        assert loc.find("codex").version == "0.160.0"
        loc.find("codex")
        assert calls == ["codex"]
        loc.forget()
        loc.find("codex")
        assert calls == ["codex", "codex"]

    def test_vanished_path_is_found_again(self, tmp_path):
        first = exe(tmp_path / "a" / "codex")
        second = exe(tmp_path / "b" / "codex")
        answers = [Found(str(first), "x"), Found(str(second), "y")]
        loc = Locator(finder=lambda n, c: answers.pop(0), versioner=lambda p: "")
        assert loc.path("codex") == str(first)
        first.unlink()
        assert loc.path("codex") == str(second)

    def test_misses_are_not_cached(self, tmp_path):
        target = exe(tmp_path / "codex")
        answers = [None, Found(str(target), "PATH")]
        loc = Locator(finder=lambda n, c: answers.pop(0), versioner=lambda p: "")
        assert loc.path("codex") is None
        assert loc.path("codex") == str(target)

    def test_bad_override_reads_as_not_found(self):
        def finder(name, configured):
            raise CliNotFound("配错了")

        loc = Locator(finder=finder)
        assert loc.path("claude", "/nope") is None
        with pytest.raises(CliNotFound):
            loc.find("claude", "/nope")

    @posix_only
    def test_real_version_reader(self, tmp_path):
        target = exe(tmp_path / "claude", "#!/bin/sh\necho '2.1.325 (Claude Code)'\n")
        assert local_cli.read_version(str(target)) == "2.1.325"
        assert local_cli.read_version(str(tmp_path / "nope")) == ""


# ── 登录状态 ─────────────────────────────────────────


class TestStatus:
    def test_claude_pro(self):
        out = json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "a@b.c", "subscriptionType": "pro"})
        assert parse_claude_status(0, out) == AuthStatus(CONNECTED, "Pro 账号", "a@b.c")

    def test_claude_max_and_console(self):
        assert parse_claude_status(0, '{"loggedIn": true, "subscriptionType": "max"}').account == "Max 账号"
        assert parse_claude_status(0, '{"loggedIn": true, "authMethod": "console"}').account == "Console 账号"
        assert parse_claude_status(0, '{"loggedIn": true, "authMethod": "api_key"}').account == "API Key"

    def test_claude_logged_out(self):
        assert parse_claude_status(1, '{"loggedIn": false}').state == LOGGED_OUT
        assert parse_claude_status(1, "Not logged in. Run claude auth login").state == LOGGED_OUT

    def test_claude_old_version_is_unknown(self):
        assert parse_claude_status(1, "error: unknown command 'auth'").state == UNKNOWN

    def test_codex(self):
        assert codex_status("chatgpt") == AuthStatus(CONNECTED, "ChatGPT 账号")
        assert codex_status("apikey").account == "API Key"
        assert codex_status("loggedin").state == CONNECTED
        assert codex_status(None).state == LOGGED_OUT
        assert codex_status("missing").state == MISSING

    def test_claude_auth_runs_status_json_and_caches(self, tmp_path):
        target = exe(tmp_path / "claude")
        seen = []

        def runner(argv):
            seen.append(argv)
            return 0, '{"loggedIn": true, "subscriptionType": "pro"}'

        now = [0.0]
        loc = Locator(finder=lambda n, c: Found(str(target), "PATH"), versioner=lambda p: "")
        auth = ClaudeAuth(locator=loc, runner=runner, clock=lambda: now[0])
        assert auth.status().state == CONNECTED
        auth.status()
        assert seen == [[str(target), "auth", "status", "--json"]]
        now[0] += 11
        auth.status()
        assert len(seen) == 2

    def test_claude_auth_missing_cli(self):
        auth = ClaudeAuth(locator=Locator(finder=lambda n, c: None), runner=lambda a: (0, ""))
        assert auth.status().state == MISSING


# ── 「连接」 ─────────────────────────────────────────


def flow_for(script: Path, marker: Path, **kw) -> LoginFlow:
    """登录命令 = 一个假脚本；「登上了」= marker 文件在。"""
    return LoginFlow(
        "codex",
        lambda: [str(script)],
        lambda: AuthStatus(CONNECTED, "ChatGPT 账号") if marker.exists() else AuthStatus(LOGGED_OUT),
        **{"poll": 0.05, "grace": 0.2, "timeout": 5.0, **kw},
    )


async def settle(flow: LoginFlow, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while flow.running:
        assert asyncio.get_running_loop().time() < deadline, "登录一直没结束"
        await asyncio.sleep(0.02)
    return flow.view()


@posix_only
class TestLoginFlow:
    async def test_success_captures_url(self, tmp_path):
        marker = tmp_path / "logged-in"
        script = exe(tmp_path / "login", f"""#!/bin/sh
echo "Opening browser to sign in…"
echo "If the browser didn't open, visit: https://auth.example.com/oauth/authorize?state=abc"
sleep 0.2
touch {marker}
echo "Successfully logged in"
""")
        flow = flow_for(script, marker)
        view = await flow.start()
        assert view["state"] == RUNNING and view["message"] == "浏览器里登录中…"
        view = await settle(flow)
        assert view["state"] == SUCCEEDED
        assert view["message"] == "已连接：ChatGPT 账号"
        assert view["url"] == "https://auth.example.com/oauth/authorize?state=abc"

    async def test_stdin_stays_open_and_grace_closes_a_lingering_login(self, tmp_path):
        # claude auth login：stdin 一断就退出（「Input ended before a code was pasted」）。
        marker = tmp_path / "logged-in"
        script = exe(tmp_path / "login", f"""#!/bin/sh
touch {marker}
read line || {{ echo "Input ended before a code was pasted"; exit 3; }}
""")
        flow = flow_for(script, marker)
        await flow.start()
        view = await settle(flow)
        assert view["state"] == SUCCEEDED

    async def test_failure_is_explained(self, tmp_path):
        script = exe(tmp_path / "login", """#!/bin/sh
echo "Error: listen EADDRINUSE: address already in use 127.0.0.1:1455" >&2
exit 1
""")
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        view = await settle(flow)
        assert view["state"] == FAILED and "端口" in view["message"]

    async def test_failure_tail_is_redacted(self, tmp_path):
        token = "eyJhbGciOiJIUzI1NiJ9" + "x" * 40
        script = exe(tmp_path / "login", f"""#!/bin/sh
echo "weird thing happened {token}"
exit 2
""")
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        view = await settle(flow)
        assert view["state"] == FAILED and token not in view["message"]
        assert view["message"].startswith("登录没成功：weird thing happened")

    async def test_exit_zero_but_still_logged_out(self, tmp_path):
        script = exe(tmp_path / "login", "#!/bin/sh\nexit 0\n")
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        assert (await settle(flow))["state"] == FAILED

    async def test_timeout_kills_it(self, tmp_path):
        pid_file = tmp_path / "pid"
        script = exe(tmp_path / "login", f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
        flow = flow_for(script, tmp_path / "never", timeout=0.4)
        await flow.start()
        view = await settle(flow)
        assert view["state"] == FAILED and "还没登完" in view["message"]
        # 新写的脚本第一次跑，macOS 可能要先过一遍安全检查才真正起来：不靠 pid 文件，看进程收没收掉。
        assert flow._proc is not None and flow._proc.returncode is not None

    async def test_cancel(self, tmp_path):
        pid_file = tmp_path / "pid"
        script = exe(tmp_path / "login", f"#!/bin/sh\necho $$ > {pid_file}\nexec sleep 30\n")
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        for _ in range(250):  # 等脚本真的跑起来（见上一条）
            if pid_file.exists() and pid_file.read_text().strip():
                break
            await asyncio.sleep(0.02)
        view = await flow.cancel()
        assert view["state"] == CANCELLED and view["message"] == "已取消"
        await asyncio.sleep(0.1)
        assert flow.view()["state"] == CANCELLED  # 看守的 task 不会再改成「失败」
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    async def test_second_start_while_running_is_the_same_login(self, tmp_path):
        script = exe(tmp_path / "login", "#!/bin/sh\nexec sleep 30\n")
        spawned = []
        real = local_cli._spawn

        async def counting(argv, env):
            spawned.append(argv)
            return await real(argv, env)

        flow = flow_for(script, tmp_path / "never", spawner=counting)
        await flow.start()
        await flow.start()
        assert len(spawned) == 1
        await flow.cancel()

    async def test_no_cli(self):
        flow = LoginFlow("claude", lambda: None, lambda: AuthStatus(MISSING))
        view = await flow.start()
        assert view["state"] == FAILED and "找不到 claude" in view["message"]

    async def test_env_has_path_and_drops_anthropic_key(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
        seen = {}

        async def spawner(argv, env):
            seen.update(env)
            raise OSError("boom")

        script = exe(tmp_path / "bin" / "claude")
        flow = flow_for(script, tmp_path / "never", spawner=spawner)
        view = await flow.start()
        assert view["state"] == FAILED
        assert "ANTHROPIC_API_KEY" not in seen
        assert seen["PATH"].split(":")[0] == str(script.parent) and "/usr/bin" in seen["PATH"]


def test_explain_login_failure():
    assert "取消" in explain_login_failure("Error: access_denied")
    assert "网络" in explain_login_failure("getaddrinfo ENOTFOUND auth.openai.com")
    assert explain_login_failure("") == "登录没成功"


# ── 两家合在一起 + HTTP ───────────────────────────────


@pytest.fixture
def agents(tmp_path):
    claude = exe(tmp_path / "bin" / "claude")
    state = {"claude": False, "codex": None}
    loc = Locator(
        finder=lambda name, configured: Found(str(claude), "/opt/homebrew/bin") if name == "claude" else None,
        versioner=lambda p: "2.1.325",
    )
    auth = ClaudeAuth(
        locator=loc,
        runner=lambda argv: (0, json.dumps({"loggedIn": state["claude"], "subscriptionType": "pro",
                                            "email": "me@example.com"})),
    )
    return LocalAgents(locator=loc, claude_auth=auth, codex_state=lambda: state["codex"]), state


class TestLocalAgents:
    def test_view_shapes(self, agents):
        la, _ = agents
        claude = la.view("claude")
        assert claude["state"] == LOGGED_OUT and claude["version"] == "2.1.325"
        assert claude["login"]["state"] == "idle"
        installer = "irm https://claude.ai/install.ps1" if os.name == "nt" else "curl -fsSL https://claude.ai/install.sh"
        assert claude["install"][0].startswith(installer)
        codex = la.view("codex")
        assert codex["state"] == MISSING and codex["path"] == ""
        assert "npm install -g @openai/codex" in codex["install"]

    def test_bad_override_is_reported(self, tmp_path):
        la = LocalAgents(claude_bin=str(tmp_path / "nope"), locator=Locator())
        view = la.view("claude")
        assert view["state"] == MISSING and "CLAUDE_BIN" in view["problem"]

    async def test_claude_probe_says_logged_out(self, agents):
        la, state = agents
        reg = ProviderRegistry(None, MemoryKeys(), local=la)
        ok, text = await probe(reg, "claude")
        assert not ok and "连接" in text
        state["claude"] = True
        ok, text = await probe(reg, "claude")
        assert ok and "Pro 账号" in text


@pytest.fixture
def lclient(store, workspace, agents, monkeypatch, tmp_path):
    la, _ = agents
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    ex = TaskExecutor(
        store, allowed_dirs=[workspace], timeout_seconds=60, auto_mode=AutoMode(),
        plan_mode=PlanMode(), permission_timeout=5,
        providers=ProviderRegistry(tmp_path / "providers.json", MemoryKeys(), local=la),
    )

    async def idle():
        await asyncio.Event().wait()

    monkeypatch.setattr(ex, "run_forever", idle)
    active = ActiveProject()
    active.set(str(workspace))
    with TestClient(create_app(store, ex, active)) as c:
        yield c


class TestApi:
    def test_listing_has_local_only_for_claude_and_codex(self, lclient):
        rows = {p["id"]: p for p in lclient.get("/providers").json()["providers"]}
        assert rows["claude"]["local"]["state"] == LOGGED_OUT
        assert rows["codex"]["local"]["state"] == MISSING
        assert "local" not in rows["deepseek"]

    def test_available_listing_for_phone_has_no_local(self, lclient):
        body = lclient.get("/providers", params={"available": "true"}).json()
        assert all(set(p) == {"id", "name", "vision"} for p in body["providers"])

    def test_login_for_key_provider_is_404(self, lclient):
        assert lclient.post("/providers/deepseek/login").status_code == 404
        assert lclient.delete("/providers/kimi/login").status_code == 404

    def test_login_without_cli_fails_in_chinese(self, lclient):
        body = lclient.post("/providers/codex/login").json()
        row = next(p for p in body["providers"] if p["id"] == "codex")
        assert row["local"]["login"]["state"] == FAILED
        assert "找不到 codex" in row["local"]["login"]["message"]

    def test_redetect(self, lclient, agents):
        _, state = agents
        state["claude"] = True
        # 缓存还在：先看到旧的
        lclient.get("/providers")
        body = lclient.post("/providers/redetect").json()
        row = next(p for p in body["providers"] if p["id"] == "claude")
        assert row["local"]["state"] == CONNECTED and row["local"]["account"] == "Pro 账号"

    def test_capability_advertised(self, lclient):
        assert "local_login" in lclient.get("/health").json().get("capabilities", [])
