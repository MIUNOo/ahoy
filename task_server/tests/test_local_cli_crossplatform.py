# SPDX-License-Identifier: AGPL-3.0-only
"""找命令行、起登录命令、收子进程：在 macOS / Linux / Windows 上都真跑一遍（2026-12-09，Windows 移植）。

``test_local_cli.py`` 里的假命令行是 /bin/sh 脚本，Windows 上起不来。这里的假命令行是一段 Python
（``fakecli.fake_cli``）：POSIX 上是带 shebang 的脚本，Windows 上是 ``.cmd`` 垫片——和 npm 装出来的
``codex.cmd`` 一个形状，所以 Windows 的 ``.cmd`` 查找、``CREATE_NEW_PROCESS_GROUP``、按进程树收这几条路
在 CI 的 Windows 机器上是真的走到的。

最后一段是只看字符串的 Windows 规则（候选目录、后缀、安装提示），在哪个系统上都跑。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from fakecli import alive, fake_cli, wait_gone

from task_server import local_cli, osproc
from task_server.local_cli import (
    CANCELLED,
    CONNECTED,
    FAILED,
    LOGGED_OUT,
    RUNNING,
    SUCCEEDED,
    AuthStatus,
    CliNotFound,
    Found,
    LoginFlow,
    cli_env,
    cli_path_env,
    discover,
)

# 假登录命令：起一个孙进程（真正的 codex 是 .cmd → node → 原生程序），把两个 pid 都记下来，然后一直等。
HANG = """
import os, subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
with open({pids!r}, "w") as f:
    f.write(f"{{os.getpid()}} {{child.pid}}")
print("Opening browser to sign in...", flush=True)
time.sleep(120)
"""


def flow_for(script: Path, marker: Path, **kw) -> LoginFlow:
    return LoginFlow(
        "codex",
        lambda: [str(script)],
        lambda: AuthStatus(CONNECTED, "ChatGPT 账号") if marker.exists() else AuthStatus(LOGGED_OUT),
        **{"poll": 0.05, "grace": 0.2, "timeout": 20.0, **kw},
    )


async def settle(flow: LoginFlow, timeout: float = 30.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while flow.running:
        assert asyncio.get_running_loop().time() < deadline, "登录一直没结束"
        await asyncio.sleep(0.02)
    return flow.view()


async def read_pids(path: Path, timeout: float = 30.0) -> list[int]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if path.exists():
            parts = path.read_text().split()
            if len(parts) == 2:
                return [int(p) for p in parts]
        await asyncio.sleep(0.05)
    raise AssertionError("假登录命令没起来")


class TestDiscoverForReal:
    def test_found_on_path_with_the_platform_separator(self, tmp_path):
        other = tmp_path / "other"
        other.mkdir()
        cli = fake_cli(tmp_path / "bin" / "codex", "print('codex-cli 0.160.0')\n")
        path = os.pathsep.join([str(other), str(cli.parent)])
        hit = discover("codex", env={"PATH": path}, home=tmp_path / "home", auto_npm=False, apps=(), system_dirs=())
        assert hit == Found(str(cli), "PATH")
        assert local_cli.read_version(str(cli)) == "0.160.0"

    def test_found_in_a_home_dir(self, tmp_path):
        sub = Path(local_cli.WINDOWS_HOME_DIRS[0] if osproc.WINDOWS else local_cli.HOME_DIRS[0])
        cli = fake_cli(tmp_path / sub / "claude", "print('2.1.325 (Claude Code)')\n")
        hit = discover("claude", env={"PATH": ""}, home=tmp_path, auto_npm=False, apps=(), system_dirs=())
        assert hit is not None and hit.path == str(cli)

    def test_configured_absolute_path(self, tmp_path):
        cli = fake_cli(tmp_path / "mine" / "codex", "print('1.0.0')\n")
        assert discover("codex", str(cli), env={"PATH": ""}, home=tmp_path) == Found(str(cli), "CODEX_BIN")
        with pytest.raises(CliNotFound, match="CODEX_BIN"):
            discover("codex", str(tmp_path / "nope" / cli.name), env={"PATH": ""}, home=tmp_path)

    def test_path_env_keeps_entries_whole(self, tmp_path):
        """PATH 按系统的分隔符切：Windows 上按 ``:`` 切会把 ``C:\\…`` 的盘符切掉。"""
        cli = fake_cli(tmp_path / "bin" / "codex", "pass\n")
        extra = str(tmp_path / "extra")
        parts = cli_path_env(str(cli), extra).split(os.pathsep)
        assert parts[0] == str(cli.parent) and parts[1] == extra
        assert all(os.path.isabs(p) for p in parts), parts
        assert len(parts) == len(set(parts))

    def test_cli_env_needs_no_pwd_module(self, tmp_path):
        cli = fake_cli(tmp_path / "bin" / "codex", "pass\n")
        env = cli_env(str(cli), {"PATH": "", "X": "1"})
        assert env["PATH"].split(os.pathsep)[0] == str(cli.parent) and env["X"] == "1"
        if osproc.WINDOWS:
            assert env["SystemRoot"] and env["USERPROFILE"], "Windows 上子进程离不了这两个"
        else:
            assert env["HOME"] and env["USER"]


class TestLoginFlowForReal:
    async def test_success_captures_url_and_keeps_stdin_open(self, tmp_path):
        marker = tmp_path / "logged-in"
        script = fake_cli(tmp_path / "login", f"""
import sys, time
print("Opening browser to sign in...", flush=True)
print("If the browser didn't open, visit: https://auth.example.com/oauth/authorize?state=abc", flush=True)
time.sleep(0.3)
open({str(marker)!r}, "w").close()
# claude auth login：stdin 一断就当成「放弃粘贴」。这里读到 EOF 就报错退出。
if sys.stdin.readline() == "":
    print("Input ended before a code was pasted", flush=True)
    sys.exit(3)
""")
        flow = flow_for(script, marker)
        view = await flow.start()
        assert view["state"] == RUNNING
        view = await settle(flow)
        assert view["state"] == SUCCEEDED and view["message"] == "已连接：ChatGPT 账号"
        assert view["url"] == "https://auth.example.com/oauth/authorize?state=abc"
        assert flow._proc is not None and flow._proc.returncode is not None

    async def test_failure_is_explained(self, tmp_path):
        script = fake_cli(tmp_path / "login", """
import sys
print("Error: listen EADDRINUSE: address already in use 127.0.0.1:1455", file=sys.stderr, flush=True)
sys.exit(1)
""")
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        view = await settle(flow)
        assert view["state"] == FAILED and "端口" in view["message"]

    async def test_cancel_takes_the_whole_process_tree(self, tmp_path):
        pids = tmp_path / "pids"
        script = fake_cli(tmp_path / "login", HANG.format(pids=str(pids)))
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        parent, child = await read_pids(pids)
        assert alive(parent) and alive(child)
        view = await flow.cancel()
        assert view["state"] == CANCELLED and view["message"] == "已取消"
        assert await asyncio.to_thread(wait_gone, parent), "登录进程没收掉"
        assert await asyncio.to_thread(wait_gone, child), "登录进程起的子进程成了孤儿"
        assert flow.view()["state"] == CANCELLED

    async def test_timeout_takes_the_whole_process_tree(self, tmp_path):
        pids = tmp_path / "pids"
        script = fake_cli(tmp_path / "login", HANG.format(pids=str(pids)))
        flow = flow_for(script, tmp_path / "never", timeout=3.0)
        await flow.start()
        parent, child = await read_pids(pids)
        view = await settle(flow)
        assert view["state"] == FAILED and "还没登完" in view["message"]
        assert await asyncio.to_thread(wait_gone, parent)
        assert await asyncio.to_thread(wait_gone, child)

    async def test_close_stops_a_running_login(self, tmp_path):
        pids = tmp_path / "pids"
        script = fake_cli(tmp_path / "login", HANG.format(pids=str(pids)))
        flow = flow_for(script, tmp_path / "never")
        await flow.start()
        parent, child = await read_pids(pids)
        await flow.close()
        assert await asyncio.to_thread(wait_gone, parent) and await asyncio.to_thread(wait_gone, child)


def test_alive_helper_is_honest():
    assert alive(os.getpid())
    done = __import__("subprocess").run([sys.executable, "-c", "import os; print(os.getpid())"],
                                        capture_output=True, text=True, check=True)
    assert wait_gone(int(done.stdout.strip()))


# ── Windows 的规则，只看字符串（哪个系统上都跑）───────────


@pytest.fixture
def as_windows(monkeypatch):
    monkeypatch.setattr(local_cli, "_windows", lambda: True)


class TestWindowsRules:
    def test_only_launchable_suffixes_count(self, as_windows, tmp_path):
        assert local_cli._exe_names("codex") == ("codex.exe", "codex.cmd", "codex.bat", "codex.com")
        assert local_cli._exe_names("codex.cmd") == ("codex.cmd",)
        for name, ok in (("codex.exe", True), ("codex.CMD", True), ("codex", False), ("codex.ps1", False),
                         ("codex.sh", False)):
            p = tmp_path / name
            p.write_text("x")
            assert local_cli._is_exe(p) is ok, name
        assert not local_cli._is_exe(tmp_path / "missing.exe")

    def test_candidates_use_windows_locations(self, as_windows):
        home = Path("home")
        env = {"ProgramFiles": "PF", "NVM_SYMLINK": "NVM"}
        rows = local_cli.candidates("codex", env=env, home=home)
        paths = [p for p, _label in rows]
        names = {p.name for p in paths}
        assert names == {"codex.exe", "codex.cmd", "codex.bat", "codex.com"}
        dirs = {str(p.parent) for p in paths}
        assert str(Path("PF") / "nodejs") in dirs and "NVM" in dirs
        assert str(home / "AppData" / "Roaming" / "npm") in dirs and str(home / ".local" / "bin") in dirs
        assert not any("Homebrew" in str(p) or "/opt/homebrew" in str(p) or ".app" in str(p) for p in paths)
        claude = [p for p, _ in local_cli.candidates("claude", env=env, home=home)]
        assert any(p.parent == home / ".claude" / "local" for p in claude)

    def test_paths_are_recognised_by_drive_or_backslash(self, as_windows):
        for text in (r"C:\tools\codex.exe", r"tools\codex.exe", "C:/tools/codex.exe", r"\\nas\tools\codex.cmd"):
            assert local_cli._looks_like_path(text), text
        assert not local_cli._looks_like_path("codex") and not local_cli._looks_like_path("codex-beta")

    def test_npm_prefix_has_no_bin_dir(self, as_windows, tmp_path):
        assert local_cli.npm_global_bin({"NPM_CONFIG_PREFIX": "prefix"}, tmp_path) == str(Path("prefix"))

    def test_install_hints(self, as_windows):
        claude = local_cli.install_commands("claude")
        assert claude[0] == "irm https://claude.ai/install.ps1 | iex" and "npm install -g @anthropic-ai/claude-code" in claude
        assert local_cli.install_commands("codex") == ("npm install -g @openai/codex",)
        assert not any("brew" in c or "curl" in c or "bash" in c for c in claude + local_cli.install_commands("codex"))

    def test_base_path_is_system32(self, as_windows):
        base = local_cli._windows_base_path({"SystemRoot": r"C:\Windows"})
        assert base[0] == r"C:\Windows\System32" and all(p.startswith("C:\\Windows") for p in base)


def test_posix_rules_unchanged(monkeypatch):
    monkeypatch.setattr(local_cli, "_windows", lambda: False)
    assert local_cli._exe_names("codex") == ("codex",)
    assert local_cli.install_commands("claude")[0].startswith("curl -fsSL https://claude.ai/install.sh")
    assert "brew install --cask codex" in local_cli.install_commands("codex")
    assert local_cli._looks_like_path("/x/codex") and not local_cli._looks_like_path("codex")
    assert local_cli.npm_global_bin({"NPM_CONFIG_PREFIX": "/x/y"}, Path("/nowhere")) == str(Path("/x/y") / "bin")
