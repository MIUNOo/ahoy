# SPDX-License-Identifier: AGPL-3.0-only
"""Windows：批处理垫片从不执行，用的是它背后的原生程序（2026-12-12）。

起因：真机上 Claude Code 是 npm 装的，命令是 ``…\\AppData\\Roaming\\npm\\claude.cmd``。我们把这个路径
原样交给 ``claude-agent-sdk``，它（正确地）拒绝执行批处理，每个 Claude 任务都失败。以前 CI 上的假命令行
自己就是 ``.cmd``，所以这一类问题一直看不出来。

三段：

1. 只看文件布局的（哪个系统上都跑）：先重现报上来的失败，再看各种安装情况下选中的是哪个程序；
2. 每个起进程的地方都不执行批处理；
3. 只在 Windows 上跑的：真的起原生程序，走 SDK 真的那条传输路径。
"""

from __future__ import annotations

import asyncio
import os
import platform
import subprocess
from pathlib import Path

import pytest
from fakecli import CMD_SHIM_EXE, native_stub, npm_layout, wheel_claude

from task_server import local_cli, osproc, runner, winshim
from task_server.local_cli import CliNotFound, Found, LocalAgents, Locator, discover

SDK_REFUSAL = "Refusing to execute batch script"
# 用户名里带空格和非 ASCII 字符的用户目录（真机上很常见）。
ODD_HOME = "张 三 é"


@pytest.fixture
def as_windows(monkeypatch):
    monkeypatch.setattr(local_cli, "_windows", lambda: True)
    monkeypatch.setattr(local_cli, "_launch_env", {})


def sdk_transport():
    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    return SubprocessCLITransport


def sdk_accepts(path: str, monkeypatch) -> None:
    """SDK 自己的路径检查（它在 ``connect()`` 里起进程之前做的那一步），按 Windows 的规则。"""
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    sdk_transport()._reject_windows_batch_cli(path)


def find(name: str, home: Path, *, path: str = "", configured: str | None = None, skipped=None):
    return discover(
        name, configured, env={"PATH": path}, home=home, auto_npm=False, apps=(), system_dirs=(),
        skipped=skipped,
    )


def npm_dir(home: Path) -> Path:
    return home / "AppData" / "Roaming" / "npm"


# ── 1. 选中的是哪个程序 ──────────────────────────────


class TestTheReportedFailure:
    def test_the_shim_is_what_used_to_be_passed_and_the_sdk_refuses_it(self, as_windows, tmp_path, monkeypatch):
        """修之前：找到的就是 ``claude.cmd``，原样当 ``cli_path``。SDK 的原话就是手机上看到的那段。"""
        shim, _real = npm_layout(npm_dir(tmp_path), "claude")
        old_answer = local_cli._which("claude", str(shim.parent))
        assert old_answer == str(shim)
        with pytest.raises(Exception, match=SDK_REFUSAL):
            sdk_accepts(old_answer, monkeypatch)

    def test_now_the_program_behind_the_shim_is_passed_and_the_sdk_accepts_it(self, as_windows, tmp_path, monkeypatch):
        shim, real = npm_layout(npm_dir(tmp_path), "claude")
        hit = find("claude", tmp_path, path=str(shim.parent))
        assert hit is not None
        assert Path(hit.path) == real.resolve() and hit.shim == str(shim)
        assert not winshim.is_batch(hit.path)
        sdk_accepts(hit.path, monkeypatch)

    def test_resolve_cli_path_never_hands_the_sdk_a_batch_file(self, as_windows, tmp_path, monkeypatch):
        shim, real = npm_layout(npm_dir(tmp_path), "claude")
        monkeypatch.setattr(
            local_cli, "LOCATOR",
            Locator(finder=lambda name, configured: find(name, tmp_path, path=str(shim.parent)), versioner=lambda p: ""),
        )
        assert Path(runner.resolve_cli_path("claude")) == real.resolve()
        # 就算哪天定位器真给了一个批处理：给人看的是「怎么办」，不是把它交给 SDK。
        monkeypatch.setattr(osproc, "WINDOWS", True)
        monkeypatch.setattr(
            local_cli, "LOCATOR", Locator(finder=lambda name, configured: Found(str(shim), "PATH"), versioner=lambda p: ""),
        )
        with pytest.raises(runner.ClaudeNotFound) as caught:
            runner.resolve_cli_path("claude")
        assert "irm https://claude.ai/install.ps1 | iex" in str(caught.value) and SDK_REFUSAL not in str(caught.value)


class TestWhichClaude:
    def test_native_exe_is_used_as_it_is(self, as_windows, tmp_path):
        exe = tmp_path / ".local" / "bin" / "claude.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        hit = find("claude", tmp_path)
        assert hit == Found(str(exe), "~/.local\\bin")

    def test_npm_install_found_in_the_home_folder(self, as_windows, tmp_path):
        shim, real = npm_layout(npm_dir(tmp_path), "claude")
        hit = find("claude", tmp_path)
        assert hit is not None and Path(hit.path) == real.resolve() and hit.shim == str(shim)

    def test_path_order_decides_between_two_installs(self, as_windows, tmp_path):
        """和在终端里敲 ``claude`` 找到的是同一个：PATH 里靠前的目录赢，不管它是 .exe 还是垫片。"""
        shim, real = npm_layout(tmp_path / "npm", "claude")
        native = tmp_path / "native" / "claude.exe"
        native.parent.mkdir()
        native.write_bytes(b"MZ")
        npm_first = os.pathsep.join([str(shim.parent), str(native.parent)])
        native_first = os.pathsep.join([str(native.parent), str(shim.parent)])
        assert Path(find("claude", tmp_path / "home", path=npm_first).path) == real.resolve()
        assert find("claude", tmp_path / "home", path=native_first).path == str(native)

    def test_exe_beats_cmd_in_the_same_folder(self, as_windows, tmp_path):
        shim, _real = npm_layout(tmp_path / "bin", "claude")
        exe = shim.parent / "claude.exe"
        exe.write_bytes(b"MZ")
        assert find("claude", tmp_path / "home", path=str(shim.parent)).path == str(exe)

    def test_relative_path_entries_and_the_current_folder_are_not_searched(self, as_windows, tmp_path, monkeypatch):
        (tmp_path / "claude.exe").write_bytes(b"MZ")
        monkeypatch.chdir(tmp_path)
        assert find("claude", tmp_path / "home", path=os.pathsep.join([".", ""])) is None

    def test_nothing_installed_is_not_installed_whatever_the_sdk_package_holds(self, as_windows, tmp_path, monkeypatch):
        """Ahoy 不带 Claude Code（2026-12-15）：没装就是没装。``claude-agent-sdk`` 的包里就算有一份
        ``_bundled/claude.exe``（源码环境里的原版包），也不去找它、不用它。"""
        import importlib.util
        from importlib.machinery import ModuleSpec

        package = tmp_path / "site-packages" / "claude_agent_sdk"
        (package / "_bundled").mkdir(parents=True)
        (package / "_bundled" / "claude.exe").write_bytes(b"MZ")
        (package / "__init__.py").write_text("", encoding="utf-8")
        asked: list[str] = []
        real_find_spec = importlib.util.find_spec

        def find_spec(name, *args):
            asked.append(name)
            if name == "claude_agent_sdk":
                return ModuleSpec(name, None, origin=str(package / "__init__.py"))
            return real_find_spec(name, *args)

        monkeypatch.setattr(importlib.util, "find_spec", find_spec)
        assert find("claude", tmp_path / "home") is None
        assert "claude_agent_sdk" not in asked, "找命令行时不该去问 SDK 装在哪"
        assert not hasattr(local_cli, "bundled_claude") and not hasattr(local_cli, "BUNDLED_LABEL")
        assert "bundled" not in {f.name for f in __import__("dataclasses").fields(Found)}

    def test_a_shim_without_its_program_is_not_usable_and_is_reported(self, as_windows, tmp_path, monkeypatch):
        """npm 装的时候没跑安装脚本：``bin/claude.exe`` 只是占位文件。这一份用不了、也没有别的退路：
        结果是「没装」，说得出跳过了谁，任务报的是那句带安装命令的话。"""
        shim, _placeholder = npm_layout(npm_dir(tmp_path), "claude", native=False)
        skipped: list[str] = []
        assert find("claude", tmp_path, skipped=skipped) is None
        assert skipped == [str(shim)]
        monkeypatch.setattr(osproc, "WINDOWS", True)
        monkeypatch.setattr(local_cli, "LOCATOR", Locator(finder=lambda name, configured: find(name, tmp_path)))
        with pytest.raises(runner.ClaudeNotFound) as caught:
            runner.resolve_cli_path("claude")
        assert "irm https://claude.ai/install.ps1 | iex" in str(caught.value)

    def test_a_native_install_later_on_path_is_used_when_the_npm_one_is_a_placeholder(self, as_windows, tmp_path):
        shim, _placeholder = npm_layout(tmp_path / "npm", "claude", native=False)
        native = tmp_path / "native" / "claude.exe"
        native.parent.mkdir()
        native.write_bytes(b"MZ")
        skipped: list[str] = []
        hit = find("claude", tmp_path / "home", path=os.pathsep.join([str(shim.parent), str(native.parent)]), skipped=skipped)
        assert hit is not None and hit.path == str(native) and skipped == [str(shim)]

    def test_placeholder_is_replaced_by_the_platform_package(self, as_windows, tmp_path):
        """占位文件旁边有 ``@anthropic-ai/claude-code-win32-x64/claude.exe``（可选依赖装上了）：用它。"""
        shim, _placeholder = npm_layout(npm_dir(tmp_path), "claude", native=False)
        package = shim.parent / "node_modules" / "@anthropic-ai" / "claude-code"
        real = package / "node_modules" / "@anthropic-ai" / "claude-code-win32-x64" / "claude.exe"
        real.parent.mkdir(parents=True)
        real.write_bytes(b"MZ")
        assert Path(find("claude", tmp_path).path) == real.resolve()

    def test_nothing_anywhere_is_none_and_the_message_says_what_to_do(self, as_windows, tmp_path, monkeypatch):
        assert find("claude", tmp_path) is None
        monkeypatch.setattr(osproc, "WINDOWS", True)
        monkeypatch.setattr(local_cli, "LOCATOR", Locator(finder=lambda name, configured: None))
        with pytest.raises(runner.ClaudeNotFound) as caught:
            runner.resolve_cli_path("claude")
        text = str(caught.value)
        assert "PowerShell" in text and "irm https://claude.ai/install.ps1 | iex" in text and "Mac" not in text
        english = runner.claude_missing("en")
        assert "Ahoy window" in english and "Check Again" in english and "Mac" not in english
        assert "irm https://claude.ai/install.ps1 | iex" in english and "PowerShell" in english
        for sentence in (text, english):
            assert "自带" not in sentence and "comes with" not in sentence and "bundled" not in sentence

    def test_the_sdk_is_never_left_to_search_by_itself(self, as_windows, tmp_path, monkeypatch):
        """SDK 在没给 ``cli_path``、包里又没有 ``_bundled/claude.exe`` 时会自己去 PATH 和
        ``~/.local/bin`` 找，找不到就抛一大段英文（``CLINotFoundError``）。我们不走到那一步：
        执行器交下去的名字从不为空，找不到在起 SDK 之前就报；真漏到 SDK 那里，那段英文也换成我们那句。"""
        from claude_agent_sdk import ClaudeAgentOptions
        from claude_agent_sdk._errors import CLINotFoundError

        transport_class = sdk_transport()
        monkeypatch.setattr(platform, "system", lambda: "Windows")
        monkeypatch.setattr(transport_class, "_find_bundled_cli", lambda self: None)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")

        async def nothing():
            return
            yield {}  # pragma: no cover

        transport = transport_class(prompt=nothing(), options=ClaudeAgentOptions(cwd=str(tmp_path)))
        with pytest.raises(CLINotFoundError) as caught:
            transport._find_cli()
        monkeypatch.setattr(osproc, "WINDOWS", True)
        shown = runner.plain_sdk_error(caught.value, "en")
        assert shown == runner.claude_missing("en") and "ClaudeAgentOptions" not in shown


    def test_an_empty_claude_bin_is_the_default_name_on_windows(self, store, monkeypatch):
        """``.env`` 里空的 ``CLAUDE_BIN=``：Windows 上当成默认名，于是每一轮都先自己找、找不到就报那句话；
        macOS 上照旧原样交下去。"""
        from task_server.executor import TaskExecutor

        monkeypatch.setattr(osproc, "WINDOWS", True)
        assert TaskExecutor(store, allowed_dirs=[], claude_bin="")._claude_bin == "claude"
        monkeypatch.setattr(local_cli, "LOCATOR", Locator(finder=lambda name, configured: None))
        with pytest.raises(runner.ClaudeNotFound):
            runner.resolve_cli_path("claude")
        monkeypatch.setattr(osproc, "WINDOWS", False)
        assert TaskExecutor(store, allowed_dirs=[], claude_bin="")._claude_bin == ""

    def test_spaces_and_non_ascii_in_the_path(self, as_windows, tmp_path, monkeypatch):
        home = tmp_path / ODD_HOME
        shim, real = npm_layout(npm_dir(home), "claude")
        for hit in (find("claude", home), find("claude", tmp_path / "x", path=str(shim.parent))):
            assert hit is not None and Path(hit.path) == real.resolve() and ODD_HOME in hit.path
            sdk_accepts(hit.path, monkeypatch)

    def test_configured_shim_is_resolved_and_a_broken_one_is_an_error(self, as_windows, tmp_path):
        shim, real = npm_layout(tmp_path / "good", "claude")
        hit = find("claude", tmp_path, configured=str(shim))
        assert Path(hit.path) == real.resolve() and hit.source == "CLAUDE_BIN" and hit.shim == str(shim)
        broken, _ = npm_layout(tmp_path / "broken", "claude", native=False)
        with pytest.raises(CliNotFound, match="批处理"):
            find("claude", tmp_path, configured=str(broken))


class TestWhichCodex:
    def test_npm_shim_leads_to_the_native_program(self, as_windows, tmp_path):
        shim, real = npm_layout(npm_dir(tmp_path), "codex")
        hit = find("codex", tmp_path)
        assert hit is not None and Path(hit.path) == real.resolve() and hit.shim == str(shim)
        env = local_cli.cli_env(hit.path, {"PATH": ""})
        # codex.js 起原生程序时设的那两个变量，我们跳过了 codex.js，自己补上。
        assert env["CODEX_MANAGED_BY_NPM"] == "1"
        assert Path(env["CODEX_MANAGED_PACKAGE_ROOT"]) == (shim.parent / "node_modules" / "@openai" / "codex").resolve()
        assert env["PATH"].split(os.pathsep)[0] == str(real.resolve().parent)

    @pytest.mark.parametrize("where", ["old-layout", "hoisted", "arm64"])
    def test_other_package_layouts(self, as_windows, tmp_path, where):
        shim, _ = npm_layout(npm_dir(tmp_path), "codex", native=False)
        package = shim.parent / "node_modules" / "@openai" / "codex"
        if where == "old-layout":  # 0.1xx 以前：vendor/<三元组>/codex/codex.exe，就在主包里
            exe = package / "vendor" / "x86_64-pc-windows-msvc" / "codex" / "codex.exe"
        elif where == "hoisted":  # 平台包被提到和主包并排
            exe = package.parent / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
        else:
            exe = (package / "node_modules" / "@openai" / "codex-win32-arm64" / "vendor"
                   / "aarch64-pc-windows-msvc" / "bin" / "codex.exe")
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        assert Path(find("codex", tmp_path).path) == exe.resolve()

    def test_shim_without_the_native_program_means_not_usable(self, as_windows, tmp_path):
        shim, _ = npm_layout(npm_dir(tmp_path), "codex", native=False)
        skipped: list[str] = []
        assert find("codex", tmp_path, skipped=skipped) is None
        assert skipped == [str(shim)]

    def test_pnpm_style_shim(self, as_windows, tmp_path):
        home = tmp_path / ODD_HOME
        folder = home / "AppData" / "Local" / "pnpm"
        target = folder / "global" / "5" / "node_modules" / "@openai" / "codex"
        exe = target / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        (target / "bin").mkdir()
        (target / "bin" / "codex.js").write_text("//\n")
        (target / "package.json").write_text("{}")
        (folder / "codex.cmd").write_text(
            '@SETLOCAL\r\n@IF EXIST "%~dp0\\node.exe" (\r\n'
            '  "%~dp0\\node.exe"  "%~dp0\\global\\5\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n) ELSE (\r\n'
            '  @SET PATHEXT=%PATHEXT:;.JS;=;%\r\n'
            '  node  "%~dp0\\global\\5\\node_modules\\@openai\\codex\\bin\\codex.js" %*\r\n)\r\n',
            newline="",
        )
        assert Path(find("codex", home).path) == exe.resolve()


class TestShimReading:
    @pytest.mark.parametrize("path, batch", [
        (r"C:\Users\a\AppData\Roaming\npm\claude.cmd", True), (r"C:\x\CLAUDE.CMD", True), ("run.bat", True),
        (r"C:\x\claude.cmd. ", True), (r"C:\x\claude.cmd:stream", True), (r"C:\x.cmd\claude.exe", True),
        (r"C:\Users\a\.local\bin\claude.exe", False), ("/usr/local/bin/claude", False), (r"C:\cmd\claude.exe", False),
    ])
    def test_is_batch(self, path, batch):
        assert winshim.is_batch(path) is batch

    def test_unreadable_or_strange_shims_resolve_to_nothing(self, tmp_path):
        assert winshim.resolve(tmp_path / "missing.cmd", "claude") is None
        odd = tmp_path / "odd.cmd"
        odd.write_text("@echo off\r\nnode something.js %*\r\n")
        assert winshim.shim_targets(odd) == [] and winshim.resolve(odd, "claude") is None
        huge = tmp_path / "huge.cmd"
        huge.write_bytes(b'"%dp0%\\x.exe"\r\n' + b"x" * (winshim.MAX_SHIM_BYTES + 1))
        assert winshim.shim_targets(huge) == []

    def test_a_target_that_is_itself_a_batch_file_is_not_followed(self, tmp_path):
        inner = tmp_path / "inner.cmd"
        inner.write_text("@echo off\r\n")
        outer = tmp_path / "outer.cmd"
        outer.write_text(CMD_SHIM_EXE.format(target="inner.cmd"), newline="")
        assert winshim.resolve(outer, "claude") is None

    def test_an_exe_that_is_not_a_program_is_not_used(self, tmp_path):
        (tmp_path / "tool.exe").write_text("not a program")
        shim = tmp_path / "tool.cmd"
        shim.write_text(CMD_SHIM_EXE.format(target="tool.exe"), newline="")
        assert winshim.resolve(shim, "tool") is None
        (tmp_path / "tool.exe").write_bytes(b"MZ..")
        assert winshim.resolve(shim, "tool") == ((tmp_path / "tool.exe").resolve(), {})


# ── 2. 哪里都不执行批处理 ────────────────────────────


class TestNoBatchFileIsEverStarted:
    @pytest.fixture
    def no_process(self, monkeypatch):
        """任何起进程的调用都算失败。"""
        def boom(*args, **kwargs):
            raise AssertionError(f"起了进程：{args[:1]}")

        async def aboom(*args, **kwargs):
            raise AssertionError(f"起了进程：{args[:1]}")

        monkeypatch.setattr(subprocess, "run", boom)
        monkeypatch.setattr(subprocess, "Popen", boom)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", aboom)

    def test_refuse_batch_only_on_windows(self, monkeypatch):
        monkeypatch.setattr(local_cli, "_windows", lambda: False)
        local_cli.refuse_batch("/x/claude.cmd")
        monkeypatch.setattr(local_cli, "_windows", lambda: True)
        local_cli.refuse_batch(r"C:\x\claude.exe")
        with pytest.raises(OSError):
            local_cli.refuse_batch(r"C:\x\claude.cmd")

    def test_version_and_status_probes(self, as_windows, no_process, tmp_path):
        shim = tmp_path / "claude.cmd"
        shim.write_text("@echo 9.9.9\r\n")
        assert local_cli.read_version(str(shim)) == ""
        assert local_cli._run_status([str(shim), "auth", "status", "--json"]) == (-1, "")

    def test_codex_login_probe(self, as_windows, no_process, tmp_path, monkeypatch):
        from task_server import providers

        shim = tmp_path / "codex.cmd"
        shim.write_text("@echo Logged in using ChatGPT\r\n")
        monkeypatch.setattr(providers, "resolve_codex_bin", lambda configured: str(shim))
        assert providers.CodexLogin("codex")._probe() is None

    async def test_codex_app_server_spawn(self, as_windows, no_process, tmp_path):
        from task_server.codex_runner import CodexClient, CodexNotFound

        shim = tmp_path / "codex.cmd"
        shim.write_text("@echo off\r\n")
        with pytest.raises(CodexNotFound):
            # 参数里带 cmd.exe 会当成命令的字符：这正是不能经批处理的原因。
            await CodexClient.spawn(str(shim), ["app-server", "-c", 'x="a"&calc.exe'], cwd=tmp_path)

    async def test_login_command(self, as_windows, no_process, tmp_path):
        shim = tmp_path / "claude.cmd"
        shim.write_text("@echo off\r\n")
        flow = local_cli.LoginFlow("claude", lambda: [str(shim), "auth", "login"], lambda: local_cli.AuthStatus("logged_out"))
        view = await flow.start()
        assert view["state"] == local_cli.FAILED

    def test_npm_is_asked_through_node_not_through_npm_cmd(self, as_windows, tmp_path, monkeypatch):
        folder = tmp_path / "nodejs"
        (folder / "node_modules" / "npm" / "bin").mkdir(parents=True)
        (folder / "npm.cmd").write_text("@echo off\r\n")
        assert local_cli._npm_argv(str(folder / "npm.cmd")) is None, "没有 node.exe：不问 npm"
        (folder / "node.exe").write_bytes(b"MZ")
        (folder / "node_modules" / "npm" / "bin" / "npm-cli.js").write_text("//\n")
        seen: list[list[str]] = []

        def fake_run(argv, **kwargs):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, stdout=str(tmp_path / "prefix").encode(), stderr=b"")

        monkeypatch.setattr(subprocess, "run", fake_run)
        monkeypatch.setattr(local_cli, "_npm_prefix_cache", {})
        assert local_cli.npm_global_bin({"PATH": str(folder)}, tmp_path) == str(tmp_path / "prefix")
        assert seen == [[str(folder / "node.exe"), str(folder / "node_modules" / "npm" / "bin" / "npm-cli.js"), "prefix", "-g"]]


class TestWhatTheWindowIsTold:
    def agents(self, home: Path) -> LocalAgents:
        locator = Locator(
            finder=lambda name, configured: find(name, home),
            versioner=lambda path: "2.1.337",
        )
        auth = local_cli.ClaudeAuth("claude", locator=locator, runner=lambda argv: (0, '{"loggedIn": true}'))
        return LocalAgents(locator=locator, claude_auth=auth)

    def test_npm_install_is_described_by_the_program_that_runs(self, as_windows, tmp_path):
        shim, real = npm_layout(npm_dir(tmp_path), "claude")
        view = self.agents(tmp_path).view("claude")
        assert Path(view["path"]) == real.resolve() and view["shim"] == str(shim)
        assert view["state"] == "connected" and "bundled" not in view and view["unusable"] == []

    def test_nothing_installed_is_missing_with_the_install_commands(self, as_windows, tmp_path):
        view = self.agents(tmp_path / "home").view("claude")
        assert view["state"] == "missing" and view["path"] == "" and view["version"] == "" and "bundled" not in view
        assert view["install"] == ["irm https://claude.ai/install.ps1 | iex", "npm install -g @anthropic-ai/claude-code"]

    def test_a_placeholder_npm_install_is_missing_and_names_the_shim(self, as_windows, tmp_path, monkeypatch):
        """npm 装的那份只有占位文件：窗口拿到的是「没装」+ 那个用不了的垫片 + 安装命令（最后一条是 npm 的，修它用）。"""
        shim, _placeholder = npm_layout(tmp_path / "npm", "claude", native=False)
        monkeypatch.setenv("PATH", str(shim.parent))
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        monkeypatch.setattr(local_cli, "npm_global_bin", lambda env=None, home=None: None)
        locator = Locator(versioner=lambda path: "")
        view = LocalAgents(locator=locator).view("claude")
        assert view["state"] == "missing" and view["path"] == "" and view["unusable"] == [str(shim)]
        assert view["install"][-1] == "npm install -g @anthropic-ai/claude-code"

    def test_status_is_asked_of_the_same_program(self, as_windows, tmp_path):
        """窗口里那句「已登录」问的是谁，就起谁。"""
        _shim, real = npm_layout(npm_dir(tmp_path), "claude")
        asked: list[str] = []
        locator = Locator(finder=lambda name, configured: find(name, tmp_path), versioner=lambda path: "")
        auth = local_cli.ClaudeAuth(
            "claude", locator=locator, runner=lambda argv: asked.append(argv[0]) or (0, '{"loggedIn": true}'),
        )
        LocalAgents(locator=locator, claude_auth=auth).view("claude")
        assert asked == [str(real.resolve())] == [locator.path("claude", "claude")]

    def test_unusable_shim_is_listed_by_the_default_locator(self, as_windows, tmp_path, monkeypatch):
        shim, _ = npm_layout(tmp_path / "npm", "codex", native=False)
        monkeypatch.setenv("PATH", str(shim.parent))
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        monkeypatch.setattr(local_cli, "npm_global_bin", lambda env=None, home=None: None)
        locator = Locator(versioner=lambda path: "")
        assert locator.find("codex", "codex") is None
        assert locator.skipped("codex", "codex") == (str(shim),)
        view = LocalAgents(locator=locator, codex_state=lambda: "missing").view("codex")
        assert view["state"] == "missing" and view["unusable"] == [str(shim)]

    def test_not_installed_is_not_remembered_once_the_user_installs(self, as_windows, tmp_path):
        locator = Locator(finder=lambda name, configured: find(name, tmp_path), versioner=lambda p: "1.0.0")
        assert locator.find("claude", "claude") is None
        _shim, real = npm_layout(npm_dir(tmp_path), "claude")
        hit = locator.find("claude", "claude")
        assert hit is not None and Path(hit.path) == real.resolve() and hit.version == "1.0.0"


def test_codex_missing_text_has_an_english_form():
    """Windows 上「Codex 用不了」那句的英文认得出来（中文在 Windows 上才是这一句）。"""
    from task_server import providers

    chinese = "这台电脑上找不到能用的 codex 命令行：在 PowerShell 里运行 npm install -g @openai/codex"
    english = providers.localize_provider_error(chinese, "en")
    assert english.startswith("Ahoy can't find Codex") and "Ahoy window" in english and "Mac" not in english
    if os.name == "nt":
        assert providers.CODEX_MISSING.startswith("这台电脑上找不到能用的 codex 命令行")
    else:
        assert providers.CODEX_MISSING.startswith("这台 Mac 上找不到 codex 命令行")


# ── 3. Windows 上真的起一遍 ──────────────────────────

windows_only = pytest.mark.skipif(os.name != "nt", reason="要真的起 Windows 原生程序")

FAKE_CLAUDE = """
import json, os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("2.1.337 (Claude Code)")
elif args[:2] == ["auth", "status"]:
    print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "pro"}))
else:
    with open(os.environ["FAKE_CLAUDE_ARGS"], "w", encoding="utf-8") as handle:
        json.dump(args, handle)
    sys.stdin.read()
"""

FAKE_CODEX = """
import os, sys
args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.177.3")
elif args == ["login", "status"]:
    print("Logged in using ChatGPT" if os.environ.get("CODEX_MANAGED_BY_NPM") == "1" else "Not logged in")
"""


async def sdk_connect(cli_path: str, cwd: Path) -> None:
    """走 SDK 真的那条路：``SubprocessCLITransport.connect()``（检查路径、起进程），然后关掉。"""
    from claude_agent_sdk import ClaudeAgentOptions

    async def nothing():
        return
        yield {}  # pragma: no cover

    transport = sdk_transport()(prompt=nothing(), options=ClaudeAgentOptions(cli_path=cli_path, cwd=str(cwd)))
    try:
        await transport.connect()
    finally:
        await transport.close()


@windows_only
class TestOnWindowsForReal:
    async def test_npm_install_in_an_odd_folder_goes_through_the_real_sdk(self, tmp_path, monkeypatch):
        """报上来的那种安装（npm 的 ``claude.cmd``），用户目录里带空格和非 ASCII 字符。"""
        home = tmp_path / ODD_HOME
        shim, real = npm_layout(npm_dir(home), "claude", FAKE_CLAUDE)
        args_file = tmp_path / "args.json"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(args_file))

        # 修之前交给 SDK 的就是垫片：它拒绝，原话和手机上那段一样。
        with pytest.raises(Exception, match=SDK_REFUSAL):
            await sdk_connect(str(shim), tmp_path)
        assert not args_file.exists()

        hit = find("claude", home, path=str(shim.parent))
        assert hit is not None and Path(hit.path) == real.resolve() and hit.shim == str(shim)
        assert local_cli.read_version(hit.path) == "2.1.337"
        code, output = local_cli._run_status([hit.path, "auth", "status", "--json"])
        assert local_cli.parse_claude_status(code, output).state == local_cli.CONNECTED

        await sdk_connect(hit.path, tmp_path)
        for _ in range(100):
            if args_file.exists() and args_file.stat().st_size:
                break
            await asyncio.sleep(0.1)
        assert "stream-json" in args_file.read_text(encoding="utf-8"), "SDK 真的把这个程序起起来了"

    async def test_native_exe_goes_through_the_real_sdk(self, tmp_path, monkeypatch):
        exe = native_stub(tmp_path / "home" / ".local" / "bin" / "claude.exe", FAKE_CLAUDE)
        monkeypatch.setenv("FAKE_CLAUDE_ARGS", str(tmp_path / "args.json"))
        hit = find("claude", tmp_path / "home")
        assert hit is not None and hit.path == str(exe) and not hit.shim
        await sdk_connect(hit.path, tmp_path)

    def test_a_real_claude_code_found_like_a_users_install_starts(self, tmp_path):
        """一个真的 Claude Code，当成用户自己装的那样找到（它所在的目录在 PATH 里）：路径原样用，起得来。

        真的程序借的是测试环境里 ``claude-agent-sdk`` 原版包带的那份（:func:`fakecli.wheel_claude`）；
        安装包里没有它，Ahoy 也不会自己去找它。``--version`` 不联网、不要登录。
        """
        from claude_agent_sdk._cli_version import __cli_version__

        exe = wheel_claude()
        if exe is None:
            pytest.skip("这个环境的 claude-agent-sdk 包里没有 claude.exe，没有真的命令行可借")
        hit = find("claude", tmp_path / "home", path=str(exe.parent))
        assert hit is not None and Path(hit.path) == exe and not hit.shim and hit.source == "PATH"
        assert not winshim.is_batch(hit.path)
        sdk_transport()._reject_windows_batch_cli(hit.path)
        assert local_cli.read_version(hit.path, timeout=120) == __cli_version__
        configured = find("claude", tmp_path / "home", configured=str(exe))
        assert configured == Found(str(exe), "CLAUDE_BIN")

    def test_nothing_installed_is_none_although_the_sdk_package_has_a_copy(self, tmp_path):
        """没装就是没装：真的 ``discover``、真的包（里面有没有那一份都一样），什么都不给。"""
        hit = discover("claude", env={"PATH": ""}, home=tmp_path / "home", auto_npm=False, apps=(), system_dirs=())
        assert hit is None

    def test_codex_from_npm_runs_the_native_program_with_the_shims_environment(self, tmp_path, monkeypatch):
        from task_server import providers

        home = tmp_path / ODD_HOME
        shim, real = npm_layout(npm_dir(home), "codex", FAKE_CODEX)
        hit = find("codex", home)
        assert hit is not None and Path(hit.path) == real.resolve() and hit.shim == str(shim)
        assert local_cli.read_version(hit.path) == "0.177.3"
        monkeypatch.setattr(providers, "resolve_codex_bin", lambda configured: hit.path)
        assert providers.CodexLogin("codex")._probe() == "chatgpt"

    def test_a_real_batch_file_is_refused_not_run(self, tmp_path):
        marker = tmp_path / "ran.txt"
        shim = tmp_path / "claude.cmd"
        shim.write_text(f'@echo ran> "{marker}"\r\n@echo 1.2.3\r\n')
        assert local_cli.read_version(str(shim)) == ""
        assert local_cli._run_status([str(shim), "auth", "status"]) == (-1, "")
        assert not marker.exists()
