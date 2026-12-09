# SPDX-License-Identifier: AGPL-3.0-only
"""``scripts/install-launchagents.sh`` 不带参数装哪几个（2026-11-30）。

不带参数只装 App 要的 ws + taskserver：SIP 电话入口已停用，SIP 网关没有火山凭据就起不来，
装上它 launchd 就每 5 秒拉起一次。``--uninstall`` 不带参数照旧卸掉**可能装过的全部**。

**不碰真的 launchd**：装只跑 ``--dry-run``（脚本在动任何东西之前就退出）；卸载用一个假
``launchctl`` + 临时 ``HOME``，和 ``test_gatewayctl.py`` 同一个办法。
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="scripts/install-launchagents.sh 是 bash + launchctl 的脚本，装的是 macOS 的 LaunchAgent；Windows 不用它",
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "install-launchagents.sh"
LABELS = {
    "asterisk": "com.speech2agent.asterisk",
    "gateway": "com.speech2agent.gateway",
    "ws": "com.speech2agent.wsgateway",
    "taskserver": "com.speech2agent.taskserver",
    "iroh": "com.speech2agent.irohbridge",
}


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "launchctl"
    fake.write_text('#!/bin/bash\necho "$*" >> "$FAKE_CALLS"\nexit 0\n')
    fake.chmod(0o755)
    home = tmp_path / "home"
    (home / "Library" / "LaunchAgents").mkdir(parents=True)
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "FAKE_CALLS": str(tmp_path / "calls"),
    }


def run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30, check=False
    )


def test_default_install_is_only_what_the_app_needs(env):
    result = run(env, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[dry-run] 会装：ws taskserver"
    assert not Path(env["FAKE_CALLS"]).exists(), "dry-run 一条 launchctl 都不该跑"


def test_sip_and_asterisk_only_when_named(env):
    result = run(env, "--dry-run", "asterisk", "gateway")
    assert result.stdout.strip() == "[dry-run] 会装：asterisk gateway"


def test_default_uninstall_still_covers_everything(env):
    result = run(env, "--dry-run", "--uninstall")
    assert result.stdout.strip() == "[dry-run] 会卸掉：asterisk gateway ws taskserver iroh"


def test_uninstall_removes_every_plist_that_might_be_there(env):
    agents = Path(env["HOME"]) / "Library" / "LaunchAgents"
    for label in LABELS.values():
        (agents / f"{label}.plist").write_text("<plist/>")
    result = run(env, "--uninstall")
    assert result.returncode == 0, result.stderr
    assert list(agents.iterdir()) == []
    calls = Path(env["FAKE_CALLS"]).read_text().splitlines()
    for label in LABELS.values():
        assert any(c.startswith("bootout ") and c.endswith(f"/{label}") for c in calls), label


def test_unknown_argument_is_refused(env):
    result = run(env, "--bogus")
    assert result.returncode == 1
    assert "--dry-run" in result.stderr
