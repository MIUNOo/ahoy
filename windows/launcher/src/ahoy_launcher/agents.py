# SPDX-License-Identifier: AGPL-3.0-only
"""Is Claude Code or Codex installed and signed in on this computer?

Uses the task server's own detection (:mod:`task_server.local_cli`), so the launcher reports what
the task server will find: the same search over ``PATH``, npm's folder and the usual install
places, and the same status commands (``claude auth status --json``, ``codex login status``).
Only the verdict is read. No credential file is opened and the account's e-mail is not shown.

The path reported is the program that will really be started. npm installs ``claude.cmd`` /
``codex.cmd``; a batch file is never run (its arguments would pass through ``cmd.exe``), so the task
server reads the file and uses the native program behind it. When the user has no Claude Code of
their own, the copy inside the ``claude-agent-sdk`` package is used and the report says so.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MISSING = "missing"
LOGGED_OUT = "logged_out"
CONNECTED = "connected"
UNKNOWN = "unknown"

TITLES = {"claude": "Claude Code", "codex": "Codex"}
LOGIN_COMMANDS = {"claude": "claude auth login", "codex": "codex login"}
UPDATE_COMMANDS = {"claude": "claude update", "codex": "npm install -g @openai/codex@latest"}


@dataclass(frozen=True, slots=True)
class AgentReport:
    name: str
    state: str
    path: str = ""
    version: str = ""
    problem: str = ""
    install: tuple[str, ...] = field(default=())
    # The .cmd file this program was found through (npm), if any.
    shim: str = ""
    # True: the user has no usable Claude Code of their own; the copy that comes with Ahoy is used.
    bundled: bool = False
    # Batch files that were found but cannot be used (the program behind them was not found).
    unusable: tuple[str, ...] = field(default=())
    # Codex only: the installed version is too old for the newest models. ("GPT-6.3-Astra", "0.177.0")
    outdated: tuple[str, str] | None = None

    @property
    def title(self) -> str:
        return TITLES.get(self.name, self.name)

    @property
    def usable(self) -> bool:
        """Found and not known to be signed out."""
        return self.state in (CONNECTED, UNKNOWN)

    @property
    def login_command(self) -> str:
        """What to type in PowerShell to sign in. The copy that comes with Ahoy is not on ``PATH``,
        so it is called by its full path."""
        args = LOGIN_COMMANDS.get(self.name, "").split(" ", 1)[-1]
        if self.bundled and self.path:
            return f'& "{self.path}" {args}'
        return LOGIN_COMMANDS.get(self.name, "")


def detect(claude_bin: str | None = None, codex_bin: str | None = None) -> list[AgentReport]:
    """Look for both command-line tools. Never raises: a failed check is reported as such."""
    try:
        from task_server.local_cli import LocalAgents
        from task_server.providers import CodexLogin

        codex_login = CodexLogin(codex_bin or "codex")
        local = LocalAgents(
            claude_bin=claude_bin or "claude",
            codex_bin=codex_bin or "codex",
            codex_state=codex_login.state,
            codex_forget=codex_login.forget,
        )
    except Exception as exc:
        return [AgentReport(name, UNKNOWN, problem=f"could not check ({exc.__class__.__name__})") for name in TITLES]
    reports = []
    for name in ("claude", "codex"):
        try:
            view = local.view(name)
        except Exception as exc:
            reports.append(AgentReport(name, UNKNOWN, problem=f"could not check ({exc.__class__.__name__})"))
            continue
        outdated = None
        if name == "codex" and view.get("version"):
            # OpenAI offers a model only to a Codex CLI that is new enough for it; an old CLI simply
            # does not list the newest models. Say so, with the version that is needed.
            try:
                from task_server.models import codex_too_old_for

                newest = codex_too_old_for(str(view["version"]))
                outdated = (newest.name, newest.min_cli) if newest else None
            except Exception:
                outdated = None
        reports.append(AgentReport(
            name=name,
            state=str(view.get("state") or UNKNOWN),
            path=str(view.get("path") or ""),
            version=str(view.get("version") or ""),
            problem="configured path does not exist" if view.get("problem") else "",
            install=tuple(view.get("install") or ()),
            shim=str(view.get("shim") or ""),
            bundled=bool(view.get("bundled")),
            unusable=tuple(str(item) for item in view.get("unusable") or ()),
            outdated=outdated,
        ))
    return reports


def describe(report: AgentReport) -> list[str]:
    """One agent in plain words (one or more lines)."""
    where = report.path + (f", version {report.version}" if report.version else "")
    notes = []
    if report.bundled:
        notes.append("    This is the copy of Claude Code that comes with Ahoy; none of your own was found.")
    for path in report.unusable:
        notes.append(f"    Found {path}, but it cannot be used: it is a batch file and the program behind it was not found.")
        if report.install:
            notes.append(f"    To update it, open PowerShell and run:  {report.install[-1]}")
        break
    if report.outdated:
        model, needed = report.outdated
        notes.append(f"    This version is too old for the newest models: {model} needs {report.title} {needed} or later.")
        notes.append(f"    To update, open PowerShell and run:  {UPDATE_COMMANDS[report.name]}")
    if report.state == CONNECTED:
        return [f"{report.title}: installed and signed in ({where}).", *notes]
    if report.state == LOGGED_OUT:
        return [
            f"{report.title}: installed ({where}), but NOT signed in.",
            f"    To sign in, open PowerShell and run:  {report.login_command}",
            *notes,
        ]
    if report.state == UNKNOWN and report.path:
        return [
            f"{report.title}: installed ({where}). Ahoy could not tell whether it is signed in.",
            f"    If tasks fail, open PowerShell and run:  {report.login_command}",
            *notes,
        ]
    if report.state == UNKNOWN:
        return [f"{report.title}: {report.problem or 'could not check'}."]
    lines = [f"{report.title}: not found on this computer."]
    if report.problem:
        key = "CLAUDE_BIN" if report.name == "claude" else "CODEX_BIN"
        lines.append(f"    {key} in the settings file points to a file that does not exist or cannot be run.")
    if notes:
        return lines + notes
    for command in report.install:
        lines.append(f"    To install, open PowerShell and run:  {command}")
        break
    return lines


def summary(reports: list[AgentReport]) -> list[str]:
    """Every agent, plus a loud note when none can be used."""
    lines: list[str] = []
    for report in reports:
        lines.extend(describe(report))
    if not any(report.usable and report.path for report in reports):
        lines.append("")
        lines.append("!! Neither Claude Code nor Codex is ready. Ahoy starts anyway and the phone can connect,")
        lines.append("!! but tasks will fail until one of them is installed and signed in (commands above).")
        lines.append("!! After that, press R in this window to check again.")
    return lines
