# SPDX-License-Identifier: AGPL-3.0-only
"""The launcher end to end, with stand-in services: first run, folders, start, pairing, stop."""

from __future__ import annotations

import argparse
import socket
import threading
from pathlib import Path

import pytest

from ahoy_launcher import agents, app, envfile, folders, procs
from conftest import TOKEN, ScriptedConsole, pid_alive, wait_until
from test_pairpage import modules_from_svg
from voice_gateway import pair, qr


def run_args(**overrides) -> argparse.Namespace:
    values = {"command": "run", "no_ui": True, "folder": None, "confirm_broad": False, "no_browser": True}
    values.update(overrides)
    return argparse.Namespace(**values)


class Running:
    """The launcher's ``run`` in a thread, the way the Start Menu entry runs it in a window."""

    def __init__(self, ctx, args):
        self.ctx = ctx
        self.code = None
        self.thread = threading.Thread(target=self._run, args=(args,), daemon=True)
        self.thread.start()

    def _run(self, args):
        self.code = app.cmd_run(args, self.ctx)

    def wait_started(self) -> bool:
        return wait_until(lambda: len(procs.read_state(self.ctx.paths).get("services", {})) == 2
                          and "Ahoy is running." in self.ctx.console.text, 40)

    def finish(self, timeout=40) -> int:
        self.thread.join(timeout)
        assert not self.thread.is_alive(), "the launcher did not finish:\n" + self.ctx.console.text
        return self.code


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake = tmp_path / "users" / "alice"
    (fake / "Documents").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    return fake


def test_start_pair_and_stop_without_a_person(paths, project, fake_services, make_ctx, home):
    ctx = make_ctx()
    running = Running(ctx, run_args(folder=[str(project)]))
    try:
        assert running.wait_started(), ctx.console.text
        pids = list(procs.read_state(paths)["services"].values())
        assert all(pid_alive(pid) for pid in pids)

        # The folder went through the check and is what the (stand-in) task server now reports.
        stored = folders.split(envfile.read(paths.env_file)["ALLOWED_DIRS"])
        assert len(stored) == 1 and Path(stored[0]).samefile(project)
        assert procs.task_health(fake_services["task"])["allowed_dirs"] == 1

        # The pairing page holds exactly the code for this computer's link.
        link = pair.PairingLink("192.168.1.20", fake_services["ws"], TOKEN)
        code = qr.encode(link.url, level="M")
        expected = {(x, y) for y, row in enumerate(code.modules) for x, dark in enumerate(row) if dark}
        assert modules_from_svg(paths.pairing_page.read_text(encoding="utf-8")) == expected
        assert "token=***" in ctx.console.text

        status = make_ctx()
        assert app.cmd_status(argparse.Namespace(), status) == 0

        # A second copy refuses to start and does not disturb the first.
        second = make_ctx()
        assert app.cmd_run(run_args(), second) == app.EXIT_ALREADY_RUNNING
        assert "already running" in second.console.text
        assert all(pid_alive(pid) for pid in pids)

        assert procs.request_stop(paths, timeout=30) == "stopped"
        assert running.finish() == app.EXIT_OK
    finally:
        procs.leave_request(paths.stop_request)
        running.thread.join(30)
    assert wait_until(lambda: not any(pid_alive(pid) for pid in pids), 10)
    assert not paths.pairing_page.exists() and not paths.state.exists()
    assert not procs.is_running(paths)
    text = ctx.console.text
    assert TOKEN not in text
    assert "New-NetFirewallRule" in text and f"-LocalPort {fake_services['ws']}" in text
    assert "The task service stopped." in text and "The gateway stopped." in text
    assert "stopped cleanly" in paths.log_file("task-server").read_text(encoding="utf-8")
    assert app.cmd_status(argparse.Namespace(), make_ctx()) == 1


@pytest.mark.parametrize("which", ["home", "root", "missing"])
def test_a_refused_folder_stops_the_unattended_run_before_anything_starts(
    paths, project, fake_services, make_ctx, home, which
):
    candidate = {"home": str(home), "root": str(Path(project.anchor)), "missing": str(project / "nope")}[which]
    ctx = make_ctx()
    assert app.cmd_run(run_args(folder=[candidate]), ctx) == app.EXIT_FOLDER_REFUSED
    assert "Refused:" in ctx.console.text
    assert envfile.read(paths.env_file).get("ALLOWED_DIRS", "") == ""
    assert "Starting Ahoy" not in ctx.console.text
    assert not procs.port_open("127.0.0.1", fake_services["task"], timeout=0.3)


def test_a_wide_folder_needs_the_explicit_flag_when_unattended(paths, fake_services, make_ctx, home):
    ctx = make_ctx()
    assert app.cmd_run(run_args(folder=[str(home / "Documents")]), ctx) == app.EXIT_FOLDER_REFUSED
    assert folders.BROAD_WARNING in ctx.console.text
    assert envfile.read(paths.env_file).get("ALLOWED_DIRS", "") == ""


def test_a_service_that_dies_on_start_is_reported_with_its_log(paths, project, fake_services, make_ctx, home):
    with open(paths.env_file, "a", encoding="utf-8") as handle:
        handle.write("FAKE_GATEWAY_MODE=die\n")
    ctx = make_ctx()
    assert app.cmd_run(run_args(folder=[str(project)]), ctx) == app.EXIT_SERVICE_FAILED
    text = ctx.console.text
    assert "The gateway stopped while starting (exit code 1)" in text
    assert "10048" in text and "used by another program" in text
    assert "fake early failure on stderr" in text
    assert TOKEN not in text and "token=***" in text
    assert wait_until(lambda: not procs.port_open("127.0.0.1", fake_services["task"], timeout=0.3), 10)
    assert not procs.is_running(paths)


def test_a_port_in_use_is_named_before_starting(paths, project, fake_services, make_ctx, home):
    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", fake_services["ws"]))
        squatter.listen(1)
        ctx = make_ctx()
        assert app.cmd_run(run_args(folder=[str(project)]), ctx) == app.EXIT_SERVICE_FAILED
    assert f"Port {fake_services['ws']} (needed by the gateway) is already used" in ctx.console.text
    assert "Starting Ahoy" not in ctx.console.text


def test_first_run_with_a_person_refusal_then_choice_then_quit(paths, project, fake_services, make_ctx, home):
    """No folder yet: the dialog opens; a refused choice is explained; the second one is taken."""
    paths.env_file.write_text(
        "\n".join(line for line in paths.env_file.read_text(encoding="utf-8").splitlines()
                  if not line.startswith("WS_AUTH_TOKEN")) + "\n", encoding="utf-8",
    )
    choices = [str(home), str(home / "Documents"), str(project)]
    console = ScriptedConsole(
        answers=["y",          # after the refused user folder: add another
                 "no", "y",    # Documents: do not confirm; add another
                 ""],          # after the project: done
        keys=[None, "p", "x", "q"],
    )
    reports = [agents.AgentReport("claude", agents.MISSING, install=("irm https://claude.ai/install.ps1 | iex",)),
               agents.AgentReport("codex", agents.MISSING)]
    ctx = make_ctx(console=console, picker=lambda: choices.pop(0), detect=lambda *a: reports,
                   network_category=lambda: "Public")
    assert app.cmd_run(run_args(no_ui=False), ctx) == app.EXIT_OK
    text = console.text
    assert "First start: created the settings file and a new connection token." in text
    token = envfile.read(paths.env_file)["WS_AUTH_TOKEN"]
    assert len(token) >= 32 and token not in text
    assert folders.REASONS["path_is_home_or_above"] in text
    assert folders.BROAD_WARNING in text and "Not added." in text
    stored = folders.split(envfile.read(paths.env_file)["ALLOWED_DIRS"])
    assert len(stored) == 1 and Path(stored[0]).samefile(project)
    assert "Neither Claude Code nor Codex is ready" in text
    assert "Ahoy is running." in text
    assert "PUBLIC" in text
    assert text.count("Pairing code for 192.168.1.20") == 2, "once at start, once for the P key"
    assert app.MENU in text
    assert "Ahoy has stopped." in text
    assert console.paused == 0, "a normal quit does not wait for Enter"
    assert not procs.is_running(paths)


def test_no_folder_chosen_still_starts_and_says_so(paths, fake_services, make_ctx, home):
    console = ScriptedConsole(keys=["q"])
    ctx = make_ctx(console=console, picker=lambda: None)
    assert app.cmd_run(run_args(no_ui=False), ctx) == app.EXIT_OK
    assert "No folder was chosen" in console.text
    assert "(none: the agent cannot work anywhere yet)" in console.text
    assert "Ahoy is running." in console.text


def test_with_a_person_a_failed_start_keeps_the_window_and_can_retry(paths, project, fake_services, make_ctx, home):
    with open(paths.env_file, "a", encoding="utf-8") as handle:
        handle.write("FAKE_TASK_MODE=die\n")

    class Console(ScriptedConsole):
        def key(self):
            key = super().key()
            if key == "r":  # the person fixed the problem, then pressed R
                paths.env_file.write_text(
                    paths.env_file.read_text(encoding="utf-8").replace("FAKE_TASK_MODE=die\n", ""), encoding="utf-8"
                )
            return key

    console = Console(keys=[None, None, "r", None, "q"])
    ctx = make_ctx(console=console)
    assert app.cmd_run(run_args(no_ui=False, folder=[str(project)]), ctx) == app.EXIT_OK
    text = console.text
    assert "The task service stopped while starting" in text
    assert "Ahoy is NOT running. Press R to try again" in text
    assert text.index("Ahoy is NOT running") < text.index("Ahoy is running.")


def test_when_the_folder_dialog_is_missing_the_path_can_be_typed(paths, project, fake_services, make_ctx, home):
    def no_dialog():
        raise folders.PickerUnavailable("no Tcl")

    console = ScriptedConsole(answers=["a", str(project), ""])
    ctx = make_ctx(console=console, picker=no_dialog)
    assert app.cmd_folders(argparse.Namespace(), ctx) == app.EXIT_OK
    assert "The folder dialog is not available" in console.text
    assert len(folders.split(envfile.read(paths.env_file)["ALLOWED_DIRS"])) == 1
    assert "used the next time Ahoy starts" in console.text


def test_folders_menu_add_remove_and_restart_request(paths, project, fake_services, make_ctx, home, tmp_path):
    other = tmp_path / "work" / "other"
    other.mkdir()
    choices = [str(project), str(other)]
    lock = procs.SingleInstance(paths.lock)
    assert lock.acquire()  # as if Ahoy were running
    try:
        console = ScriptedConsole(answers=["a", "a", "r", "1", ""])
        ctx = make_ctx(console=console, picker=lambda: choices.pop(0))
        assert app.cmd_folders(argparse.Namespace(), ctx) == app.EXIT_OK
    finally:
        lock.release()
    stored = folders.split(envfile.read(paths.env_file)["ALLOWED_DIRS"])
    assert len(stored) == 1 and Path(stored[0]).samefile(other)
    assert paths.restart_request.exists()
    assert "restarting its services" in console.text
    assert envfile.read(paths.env_file)["WS_AUTH_TOKEN"] == TOKEN


def test_restart_request_restarts_the_services_with_the_new_list(paths, project, fake_services, make_ctx, home, tmp_path):
    ctx = make_ctx()
    running = Running(ctx, run_args(folder=[str(project)]))
    try:
        assert running.wait_started(), ctx.console.text
        first = dict(procs.read_state(paths)["services"])
        other = tmp_path / "work" / "other"
        other.mkdir()
        assert app.add_folder(make_ctx(), str(other), confirm_broad=lambda p: False)
        procs.leave_request(paths.restart_request)
        assert wait_until(
            lambda: procs.read_state(paths).get("services") not in ({}, first)
            and (procs.task_health(fake_services["task"]) or {}).get("allowed_dirs") == 2, 40
        ), ctx.console.text
        assert wait_until(lambda: not any(pid_alive(pid) for pid in first.values()), 10)
    finally:
        procs.request_stop(paths, timeout=30)
        assert running.finish() == app.EXIT_OK


def test_pair_before_first_start_says_what_to_do(paths, make_ctx):
    ctx = make_ctx()
    args = argparse.Namespace(host=None, no_open=True, terminal=False)
    assert app.cmd_pair(args, ctx) == app.EXIT_ERROR
    assert "has not been started yet" in ctx.console.text


def test_pair_command_writes_the_page_and_hides_the_secret(paths, fake_services, make_ctx):
    ctx = make_ctx()
    args = argparse.Namespace(host=None, no_open=True, terminal=False)
    assert app.cmd_pair(args, ctx) == app.EXIT_OK
    assert paths.pairing_page.is_file()
    assert TOKEN not in ctx.console.text and "token=***" in ctx.console.text
    assert "Ahoy is not running" in ctx.console.text


def test_pairing_is_refused_in_words_when_the_gateway_is_local_only(paths, fake_services, make_ctx):
    envfile.set_values(paths.env_file, {"WS_HOST": "127.0.0.1"})
    ctx = make_ctx()
    assert app.show_pairing(ctx) is False
    assert "Cannot make a pairing code" in ctx.console.text
    assert not paths.pairing_page.exists()


def test_stop_command_when_nothing_runs(paths, make_ctx):
    ctx = make_ctx()
    assert app.cmd_stop(argparse.Namespace(quiet=False, timeout=1.0), ctx) == app.EXIT_OK
    assert ctx.console.text == "Ahoy is not running."


def test_command_line_defaults_to_run():
    parser = app.build_parser()
    args = parser.parse_args(["run", "--no-ui", "--folder", "C:\\code\\a", "--folder", "D:\\b"])
    assert args.no_ui and args.folder == ["C:\\code\\a", "D:\\b"] and not args.confirm_broad
    assert parser.parse_args(["stop", "--quiet"]).quiet
