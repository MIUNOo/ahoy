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
