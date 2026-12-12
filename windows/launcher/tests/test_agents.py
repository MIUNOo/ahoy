# SPDX-License-Identifier: AGPL-3.0-only
"""What the launcher says about Claude Code and Codex."""

from __future__ import annotations

from ahoy_launcher import agents
from ahoy_launcher.agents import AgentReport


def test_signed_in():
    lines = agents.describe(AgentReport("claude", agents.CONNECTED, r"C:\bin\claude.exe", "2.1.0"))
    assert lines == [r"Claude Code: installed and signed in (C:\bin\claude.exe, version 2.1.0)."]


def test_installed_but_signed_out_gives_the_command():
    lines = agents.describe(AgentReport("codex", agents.LOGGED_OUT, r"C:\npm\codex.cmd"))
    assert "NOT signed in" in lines[0]
    assert "codex login" in lines[1]


def test_missing_gives_the_install_command():
    lines = agents.describe(AgentReport("claude", agents.MISSING, install=("irm https://claude.ai/install.ps1 | iex", "npm i")))
    assert "not found" in lines[0]
    assert "irm https://claude.ai/install.ps1 | iex" in lines[1]
    assert len(lines) == 2


def test_loud_note_when_neither_is_ready():
    text = "\n".join(agents.summary([
        AgentReport("claude", agents.MISSING), AgentReport("codex", agents.LOGGED_OUT, "codex"),
    ]))
    assert "Neither Claude Code nor Codex is ready" in text
    assert "Ahoy starts anyway" in text


def test_no_note_when_one_is_ready():
    text = "\n".join(agents.summary([
        AgentReport("claude", agents.CONNECTED, "claude"), AgentReport("codex", agents.MISSING),
    ]))
    assert "Neither" not in text


def test_detect_uses_the_task_servers_search_and_reports_a_wrong_configured_path(tmp_path):
    """A configured path that does not exist: reported as missing, and no program is run."""
    reports = agents.detect(str(tmp_path / "no" / "claude.exe"), str(tmp_path / "no" / "codex.exe"))
    assert [r.name for r in reports] == ["claude", "codex"]
    assert all(r.state == agents.MISSING for r in reports)
    assert reports[0].problem
    assert reports[0].install, "the install command comes from task_server.local_cli"
    text = "\n".join(agents.summary(reports))
    assert "CLAUDE_BIN" in text and "Neither" in text


def test_the_bundled_copy_is_named_and_signed_in_by_its_full_path():
    report = AgentReport("claude", agents.LOGGED_OUT, r"C:\Ahoy\python\Lib\site-packages\claude_agent_sdk\_bundled\claude.exe",
                         "2.1.337", bundled=True)
    lines = agents.describe(report)
    assert "NOT signed in" in lines[0]
    assert lines[1].endswith(r'& "C:\Ahoy\python\Lib\site-packages\claude_agent_sdk\_bundled\claude.exe" auth login')
    assert "comes with Ahoy" in lines[2]
    assert AgentReport("claude", agents.LOGGED_OUT, r"C:\bin\claude.exe").login_command == "claude auth login"


def test_a_batch_file_that_cannot_be_used_is_named_with_the_repair():
    report = AgentReport("codex", agents.MISSING, install=("npm install -g @openai/codex",),
                         unusable=(r"C:\Users\a\AppData\Roaming\npm\codex.cmd",))
    text = "\n".join(agents.describe(report))
    assert "not found" in text and r"npm\codex.cmd" in text and "batch file" in text
    assert "npm install -g @openai/codex" in text and "To install" not in text


def test_an_old_codex_says_which_version_the_newest_model_needs():
    report = AgentReport("codex", agents.CONNECTED, r"C:\bin\codex.exe", "0.160.0", outdated=("GPT-6.3-Astra", "0.177.0"))
    text = "\n".join(agents.describe(report))
    assert "GPT-6.3-Astra needs Codex 0.177.0 or later" in text and "npm install -g @openai/codex@latest" in text


def test_row_for_the_window_carries_the_new_facts():
    from ahoy_launcher import control

    row = control.Controller._agent_row(AgentReport(
        "codex", agents.CONNECTED, r"C:\bin\codex.exe", "0.160.0", install=("npm install -g @openai/codex",),
        outdated=("GPT-6.3-Astra", "0.177.0")))
    assert row["outdated"] == {"model": "GPT-6.3-Astra", "needs": "0.177.0", "update": "npm install -g @openai/codex@latest"}
    row = control.Controller._agent_row(AgentReport(
        "claude", agents.LOGGED_OUT, r"C:\x\claude.exe", bundled=True, install=("irm x | iex", "npm i -g x"),
        unusable=(r"C:\npm\claude.cmd",)))
    assert row["bundled"] is True and row["unusable"] == r"C:\npm\claude.cmd"
    assert row["login"] == r'& "C:\x\claude.exe" auth login' and row["install"] == "npm i -g x"
    assert row["outdated"] is None
