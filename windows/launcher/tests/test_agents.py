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
    assert lines[0] == "Claude Code: not installed on this computer."
    assert lines[1] == "    To install, open PowerShell and run:  irm https://claude.ai/install.ps1 | iex"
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


def test_nothing_says_that_claude_code_comes_with_ahoy():
    """Ahoy does not include Claude Code: the sign-in command is the plain one, and no report, row
    or text of the window speaks of a copy inside Ahoy."""
    from dataclasses import fields

    from ahoy_launcher import control, strings

    report = AgentReport("claude", agents.LOGGED_OUT, r"C:\Users\a\.local\bin\claude.exe", "2.1.337")
    lines = agents.describe(report)
    assert "NOT signed in" in lines[0] and lines[1].endswith("run:  claude auth login") and len(lines) == 2
    assert report.login_command == "claude auth login"
    assert "bundled" not in {f.name for f in fields(AgentReport)}
    assert "bundled" not in control.Controller._agent_row(report)
    for table in (strings.EN, strings.ZH):
        assert "agent_bundled" not in table
        for text in table.values():
            assert "comes with Ahoy" not in text and "Ahoy 自带" not in text and "_bundled" not in text


def test_a_claude_code_from_npm_without_its_program_is_not_installed_with_the_repair():
    """npm ran without install scripts: only claude.cmd and a placeholder. Not usable, and nothing else to fall back on."""
    from ahoy_launcher import control

    report = AgentReport("claude", agents.MISSING,
                         install=("irm https://claude.ai/install.ps1 | iex", "npm install -g @anthropic-ai/claude-code"),
                         unusable=(r"C:\Users\a\AppData\Roaming\npm\claude.cmd",))
    lines = agents.describe(report)
    assert lines[0] == "Claude Code: not installed on this computer."
    assert r"npm\claude.cmd" in lines[1] and "cannot be used" in lines[1]
    assert lines[2] == "    To repair it, open PowerShell and run:  npm install -g @anthropic-ai/claude-code"
    assert len(lines) == 3
    row = control.Controller._agent_row(report)
    assert row["installed"] is False and row["state"] == "missing"
    assert row["unusable"] == r"C:\Users\a\AppData\Roaming\npm\claude.cmd"
    assert row["install"] == "npm install -g @anthropic-ai/claude-code"
    assert not report.usable or not report.path


def test_a_batch_file_that_cannot_be_used_is_named_with_the_repair():
    report = AgentReport("codex", agents.MISSING, install=("npm install -g @openai/codex",),
                         unusable=(r"C:\Users\a\AppData\Roaming\npm\codex.cmd",))
    text = "\n".join(agents.describe(report))
    assert "not installed" in text and r"npm\codex.cmd" in text and "batch file" in text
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
        "claude", agents.LOGGED_OUT, r"C:\x\claude.exe", install=("irm x | iex", "npm i -g x"),
        unusable=(r"C:\npm\claude.cmd",)))
    assert "bundled" not in row and row["unusable"] == r"C:\npm\claude.cmd"
    assert row["login"] == "claude auth login" and row["install"] == "npm i -g x"
    assert row["outdated"] is None
