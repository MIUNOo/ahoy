# SPDX-License-Identifier: AGPL-3.0-only
"""``scripts/gatewayctl.sh`` 的 stop/start 语义：「关」要一直关到再打开。

**不碰真的 launchd**：用一个假的 ``launchctl``（放在 PATH 最前面）记下每次
调用、按调用维护一份假状态；``HOME`` 指到临时目录，里面放一个假 plist，让
脚本以为服务归 launchd 托管。这台机器上的常驻服务用户随时在用，测试不能去
bootout / disable 真的 ``com.speech2agent.wsgateway``。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="scripts/gatewayctl.sh 是 bash + launchctl 的脚本，只管 macOS 上的常驻服务；Windows 不用它",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "gatewayctl.sh"
LABEL = "com.speech2agent.wsgateway"

# 假 launchctl：状态放在 $FAKE_STATE 目录里的两个标记文件。
#   disabled  —— 被 disable 过
#   loaded    —— 在跑（这里不区分 loaded 和 running）
FAKE_LAUNCHCTL = r"""#!/bin/bash
echo "$*" >> "$FAKE_STATE/calls"
case "$1" in
    print)
        # bootout 之后进程还在收尾：再被查 N 次都是 SIGTERMed（见 linger_after）。
        if [[ -f "$FAKE_STATE/linger" ]]; then
            n="$(cat "$FAKE_STATE/linger")"
            if (( n > 0 )); then
                echo $((n - 1)) > "$FAKE_STATE/linger"
                echo "	state = SIGTERMed"
                echo "		state = active"
                exit 0
            fi
        fi
        [[ -f "$FAKE_STATE/loaded" ]] || exit 113
        echo "	state = running"
        ;;
    print-disabled)
        echo "	disabled services = {"
        if [[ -f "$FAKE_STATE/disabled" ]]; then
            echo "		\"com.speech2agent.wsgateway\" => disabled"
        else
            echo "		\"com.speech2agent.wsgateway\" => enabled"
        fi
        echo "	}"
        ;;
    enable)  rm -f "$FAKE_STATE/disabled" ;;
    disable) touch "$FAKE_STATE/disabled" ;;
    bootout)
        [[ -f "$FAKE_STATE/loaded" ]] || exit 3
        if [[ -f "$FAKE_STATE/stuck" ]]; then
            echo "Boot-out failed: 5: Input/output error" >&2
            exit 5
        fi
        rm -f "$FAKE_STATE/loaded"
        if [[ -f "$FAKE_STATE/linger_after" ]]; then
            cp "$FAKE_STATE/linger_after" "$FAKE_STATE/linger"
        fi
        ;;
    kickstart)
        [[ -f "$FAKE_STATE/loaded" ]] || exit 113
        ;;
    bootstrap)
        if [[ -f "$FAKE_STATE/disabled" ]]; then
            echo "Bootstrap failed: 5: Service is disabled" >&2
            exit 5
        fi
        touch "$FAKE_STATE/loaded"
        ;;
esac
exit 0
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("launchctl", FAKE_LAUNCHCTL), ("sleep", "#!/bin/bash\nexit 0\n")):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)

    home = tmp_path / "home"
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / f"{LABEL}.plist").write_text("<plist/>")

    state = tmp_path / "state"
    state.mkdir()
    (state / "loaded").touch()  # 起点：网关在跑

    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "FAKE_STATE": str(state),
        "TMPDIR": str(tmp_path),
    }


def run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )


def calls(env: dict[str, str]) -> list[str]:
    path = Path(env["FAKE_STATE"]) / "calls"
    return path.read_text().splitlines() if path.exists() else []


def mutating(env: dict[str, str]) -> list[str]:
    """去掉只读查询（print / print-disabled），剩下的就是会改状态的。"""
    return [c for c in calls(env) if not c.startswith("print")]


def gui(label: str = LABEL) -> str:
    return f"gui/{os.getuid()}/{label}"


def test_stop_disables_before_booting_out(env):
    result = run(env, "stop", "ws")
    assert result.returncode == 0, result.stderr
    assert mutating(env) == [f"disable {gui()}", f"bootout {gui()}"]
    assert "重启后也保持关闭" in result.stdout


def test_stop_waits_until_the_process_is_really_gone(env):
    """bootout 只是发了 SIGTERM（2026-10-05 开关回弹）：进程收尾那一两秒里 launchd
    说的是 SIGTERMed。脚本得等它没了才退 0——Mac 控制台拿退 0 当「关上了」。"""
    Path(env["FAKE_STATE"], "linger_after").write_text("4")
    result = run(env, "stop", "ws")
    assert result.returncode == 0, result.stderr
    prints_after_bootout = calls(env)[calls(env).index(f"bootout {gui()}") + 1 :]
    # 4 次 SIGTERMed + 1 次「找不到服务」才算完
    assert prints_after_bootout.count(f"print {gui()}") >= 5
    assert run(env, "status", "ws").returncode == 1


def test_stop_says_so_when_the_process_will_not_go_away(env):
    """真关不掉（bootout 报错、进程一直在）：退 1、说原因，别谎称关上了。"""
    Path(env["FAKE_STATE"], "stuck").touch()
    result = run({**env, "GATEWAYCTL_STOP_WAIT_TRIES": "3"}, "stop", "ws")
    assert result.returncode == 1
    assert "没关掉" in result.stderr
    assert "Input/output error" in result.stderr
    assert "已关闭" not in result.stdout


def test_a_stopped_gateway_says_it_stays_off(env):
    run(env, "stop", "ws")
    result = run(env, "status", "ws")
    assert result.returncode == 1  # Mac app 只看退出码：1 = 没在跑
    assert "已关闭" in result.stdout


def test_start_enables_first_so_bootstrap_is_not_refused(env):
    run(env, "stop", "ws")
    Path(env["FAKE_STATE"], "calls").unlink()

    result = run(env, "start", "ws")
    assert result.returncode == 0, result.stderr
    assert mutating(env) == [
        f"enable {gui()}",
        f"kickstart {gui()}",  # 没 loaded，失败后退到 bootstrap
        f"bootstrap gui/{os.getuid()} {env['HOME']}/Library/LaunchAgents/{LABEL}.plist",
    ]
    assert run(env, "status", "ws").returncode == 0


def test_restart_does_not_quietly_turn_a_stopped_gateway_back_on(env):
    run(env, "stop", "ws")
    Path(env["FAKE_STATE"], "calls").unlink()

    result = run(env, "restart", "ws")
    assert result.returncode == 1
    assert mutating(env) == []


def test_dry_run_prints_the_commands_and_runs_none_of_them(env):
    result = run(env, "--dry-run", "stop", "ws")
    assert result.returncode == 0
    assert f"[dry-run] launchctl disable {gui()}" in result.stdout
    assert f"[dry-run] launchctl bootout {gui()}" in result.stdout
    assert mutating(env) == []
    assert Path(env["FAKE_STATE"], "loaded").exists()


def test_dry_run_start(env):
    result = run(env, "--dry-run", "start", "ws")
    assert result.returncode == 0
    assert f"[dry-run] launchctl enable {gui()}" in result.stdout
    assert mutating(env) == []


def test_dry_run_via_environment(env):
    result = run({**env, "GATEWAYCTL_DRY_RUN": "1"}, "stop", "ws")
    assert result.returncode == 0
    assert "[dry-run]" in result.stdout
    assert mutating(env) == []


# ── 任务服务（2026-09-28 晚：Mac 控制台「重启任务服务」）──────────────

TASK_LABEL = "com.speech2agent.taskserver"


@pytest.fixture
def task_env(env):
    agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
    (agents / f"{TASK_LABEL}.plist").write_text("<plist/>")
    return env


def test_restart_task_kickstarts_the_task_server(task_env):
    result = run(task_env, "restart", "task")
    assert result.returncode == 0, result.stderr
    assert mutating(task_env) == [f"kickstart -k {gui(TASK_LABEL)}"]
    assert "任务服务" in result.stdout


def test_dry_run_restart_task(task_env):
    result = run(task_env, "--dry-run", "restart", "task")
    assert result.returncode == 0
    assert f"[dry-run] launchctl kickstart -k {gui(TASK_LABEL)}" in result.stdout
    assert mutating(task_env) == []


def test_all_still_means_the_two_gateways_only(task_env):
    """all 一直是「两个网关」：老调用不该顺手把正在跑的任务也停了。"""
    result = run(task_env, "--dry-run", "stop", "all")
    assert TASK_LABEL not in result.stdout


# ── 远程服务（2026-10-30：iroh 桥，Mac 控制台「…」菜单里启停）──────────────

IROH_LABEL = "com.speech2agent.irohbridge"


@pytest.fixture
def iroh_env(env):
    agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
    (agents / f"{IROH_LABEL}.plist").write_text("<plist/>")
    return env


def test_stop_iroh_stays_off_like_the_gateway(iroh_env):
    result = run(iroh_env, "stop", "iroh")
    assert result.returncode == 0, result.stderr
    assert mutating(iroh_env) == [f"disable {gui(IROH_LABEL)}", f"bootout {gui(IROH_LABEL)}"]
    assert "远程服务" in result.stdout


def test_restart_iroh_kickstarts_the_bridge(iroh_env):
    """改了中继地址之后控制台走这条：桥重读 .env。"""
    result = run(iroh_env, "restart", "iroh")
    assert result.returncode == 0, result.stderr
    assert mutating(iroh_env) == [f"kickstart -k {gui(IROH_LABEL)}"]


def test_iroh_status_has_no_port_line(iroh_env):
    """远程服务不听 TCP：status 不该冒出一句「: 没监听」的假警告。"""
    result = run(iroh_env, "status", "iroh")
    assert result.returncode == 0
    assert "没监听" not in result.stdout


def test_all_does_not_touch_the_remote_service(iroh_env):
    result = run(iroh_env, "--dry-run", "stop", "all")
    assert IROH_LABEL not in result.stdout
