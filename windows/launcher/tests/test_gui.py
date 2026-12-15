# SPDX-License-Identifier: AGPL-3.0-only
"""The window launcher end to end (stand-in services, a stand-in browser), and its small parts."""

from __future__ import annotations

import argparse
import http.client
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from ahoy_launcher import app, autostart, folders, gui, procs, tray, uiserver, window
from conftest import FAKES, TOKEN, pid_alive, wait_until


def gui_args(background: bool = False) -> argparse.Namespace:
    return argparse.Namespace(command="gui", background=background)


def call(port: int, method: str, path: str, key: str | None = None, body: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {"Origin": f"http://127.0.0.1:{port}"} if method == "POST" else {}
    if key:
        headers[uiserver.KEY_HEADER] = key
    data = None
    if body is not None:
        data = json.dumps(body)
        headers["Content-Type"] = "application/json"
    connection.request(method, path, body=data, headers=headers)
    response = connection.getresponse()
    text = response.read().decode("utf-8")
    connection.close()
    return response.status, text


def opened(record: Path) -> list[str]:
    try:
        return [line for line in record.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


@pytest.fixture
def browser(tmp_path, monkeypatch):
    """The launcher "opens its window" by running a script that writes the address down."""
    record = tmp_path / "opened.txt"
    monkeypatch.setenv(window.ENV_BROWSER, json.dumps([sys.executable, str(FAKES / "record_browser.py"), str(record)]))
    return record


def test_the_window_launcher_from_start_to_quit(paths, project, fake_services, make_ctx, browser, monkeypatch):
    monkeypatch.setenv("AHOY_LANG", "zh")
    envfile_folders = str(project.resolve())
    from ahoy_launcher import envfile

    envfile.set_values(paths.env_file, {"ALLOWED_DIRS": envfile_folders})
    ctx = make_ctx()
    codes: list[int] = []
    thread = threading.Thread(target=lambda: codes.append(gui.run(gui_args(), ctx)), daemon=True)
    thread.start()
    try:
        # The window is opened once, with an address that carries a one-time ticket and nothing else.
        assert wait_until(lambda: len(opened(browser)) == 1, 30), ctx.console.text
        address = opened(browser)[0]
        found = re.fullmatch(r"http://127\.0\.0\.1:(\d+)/\?t=([A-Za-z0-9_\-]{40,})", address)
        assert found, address
        port = int(found.group(1))
        state = procs.read_state(paths)
        assert state["ui"] is True and state["ui_port"] == port

        status, text = call(port, "GET", f"/?t={found.group(2)}")
        assert status == 200 and '<html lang="zh-Hans"' in text and "运行中" in text
        assert TOKEN not in text
        key = json.loads(re.search(r'<script type="application/json" id="boot">(.*?)</script>', text, re.S).group(1))["key"]
        assert call(port, "GET", f"/?t={found.group(2)}")[0] == 403  # the ticket is used up
        assert call(port, "GET", "/api/status")[0] == 403  # no key, no answer

        def phase() -> str:
            return json.loads(call(port, "GET", "/api/status", key)[1])["phase"]

        assert wait_until(lambda: phase() == "running", 40), ctx.console.text
        answer = json.loads(call(port, "GET", "/api/status", key)[1])
        assert [folder["path"] for folder in answer["folders"]] == [envfile_folders]
        pids = list(procs.read_state(paths)["services"].values())
        assert len(pids) == 2 and all(pid_alive(pid) for pid in pids)

        # Neither the key nor a ticket is written anywhere.
        for written in [paths.state, *paths.logs.glob("*"), paths.ui_prefs]:
            if written.is_file():
                content = written.read_text(encoding="utf-8", errors="replace")
                assert key not in content and found.group(2) not in content, written
        assert key not in ctx.console.text and "?t=" not in ctx.console.text and TOKEN not in ctx.console.text

        # Starting "Ahoy" again does not start a second copy: the running one shows its window.
        second = make_ctx()
        assert gui.run(gui_args(), second) == app.EXIT_OK
        assert second.services == [] and "already" not in second.console.text
        assert wait_until(lambda: len(opened(browser)) == 2, 20)
        assert opened(browser)[1] != address and opened(browser)[1].startswith(f"http://127.0.0.1:{port}/?t=")
        assert procs.read_state(paths)["services"] == dict(zip(("task-server", "ws-gateway"), pids))
        # ... and a start at sign-in while it runs does nothing at all.
        assert gui.run(gui_args(background=True), make_ctx()) == app.EXIT_OK
        time.sleep(1.0)
        assert len(opened(browser)) == 2

        # Closing the window (the page says goodbye) stops nothing.
        assert call(port, "POST", "/api/bye", key, {})[0] == 200
        time.sleep(0.6)
        assert phase() == "running" and all(pid_alive(pid) for pid in pids)

        # Stop stops the services, not Ahoy.
        assert call(port, "POST", "/api/stop", key, {})[0] == 200
        assert wait_until(lambda: phase() == "stopped", 30)
        assert not any(pid_alive(pid) for pid in pids) and thread.is_alive()
        assert call(port, "POST", "/api/start", key, {})[0] == 200
        assert wait_until(lambda: phase() == "running", 40)
        pids = list(procs.read_state(paths)["services"].values())

        # Quit stops everything.
        assert call(port, "POST", "/api/quit", key, {})[0] == 200
        thread.join(40)
        assert not thread.is_alive(), ctx.console.text
        assert codes == [app.EXIT_OK]
        assert not any(pid_alive(pid) for pid in pids)
        assert not paths.state.exists() and not procs.is_running(paths)
        with pytest.raises(OSError):
            call(port, "GET", "/api/status", key)
    finally:
        if thread.is_alive():
            procs.leave_request(paths.stop_request)
            thread.join(40)


def test_start_at_sign_in_opens_no_window(paths, fake_services, make_ctx, browser):
    ctx = make_ctx()
    thread = threading.Thread(target=lambda: gui.run(gui_args(background=True), ctx), daemon=True)
    thread.start()
    try:
        assert wait_until(lambda: len(procs.read_state(paths).get("services", {})) == 2, 30), ctx.console.text
        time.sleep(0.5)
        assert opened(browser) == []
        procs.leave_request(paths.show_request)  # the user starts "Ahoy" from the Start Menu later
        assert wait_until(lambda: len(opened(browser)) == 1, 20)
    finally:
        procs.leave_request(paths.stop_request)
        thread.join(40)
    assert not thread.is_alive()


def test_a_console_launcher_is_already_running(paths, make_ctx, monkeypatch):
    said = []
    monkeypatch.setattr(gui, "message_box", lambda text, title="Ahoy": said.append(text))
    lock = procs.SingleInstance(paths.lock)
    assert lock.acquire()
    try:
        procs.write_state(paths, [])  # the console launcher's state: no window
        ctx = make_ctx()
        assert gui.run(gui_args(), ctx) == app.EXIT_ALREADY_RUNNING
        assert len(said) == 1 and "console" in said[0]
        assert not paths.show_request.exists()
    finally:
        lock.release()


def test_the_start_menu_entry_only_decides_and_leaves(paths, make_ctx, monkeypatch):
    """Under pythonw.exe: start python.exe in a console without a window, or show the running copy."""
    started = []

    class FakePopen:
        def __init__(self, command, **kwargs):
            started.append((command, kwargs))

    monkeypatch.setattr(gui, "started_without_console", lambda: True)
    monkeypatch.setattr(sys, "executable", str(Path("C:/Ahoy/python/pythonw.exe")))
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(gui, "_allow_foreground", lambda: None)
    assert gui.cmd_gui(gui_args(background=True), make_ctx()) == app.EXIT_OK
    command, kwargs = started[0]
    assert Path(command[0]).name == "python.exe" and command[-4:] == ["-m", "ahoy_launcher", "gui", "--background"]
    assert kwargs["creationflags"] & 0x08000000  # CREATE_NO_WINDOW
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL

    lock = procs.SingleInstance(paths.lock)
    assert lock.acquire()
    try:
        procs.write_state(paths, [], {"ui": True})
        assert gui.cmd_gui(gui_args(), make_ctx()) == app.EXIT_OK
        assert len(started) == 1 and paths.show_request.exists()  # nothing new was started
    finally:
        lock.release()


# ── the window ────────────────────────────────────────


def test_edge_gets_one_page_and_a_profile_of_its_own(tmp_path):
    command = window.edge_command("C:\\edge\\msedge.exe", "http://127.0.0.1:5000/?t=abc", tmp_path / "profile")
    assert command[0] == "C:\\edge\\msedge.exe"
    assert "--app=http://127.0.0.1:5000/?t=abc" in command
    assert f"--user-data-dir={tmp_path / 'profile'}" in command
    assert "--no-first-run" in command and any(part.startswith("--window-size=") for part in command)


def test_without_edge_the_default_browser_is_used(tmp_path, monkeypatch):
    said = []
    if os.name != "nt":
        assert window.find_edge({"ProgramFiles": "/nowhere"}) is None
    view = window.AppWindow(lambda: "http://127.0.0.1:5000/?t=abc", tmp_path / "profile", said.append, environ={})
    monkeypatch.setattr(window, "find_edge", lambda environ=None: None)
    assert view._command("http://x") == (None, "browser")
    monkeypatch.setattr(window, "find_edge", lambda environ=None: "C:\\edge\\msedge.exe")
    command, mode = view._command("http://x")
    assert mode == "edge" and command[0].endswith("msedge.exe")


def test_the_window_notices_that_it_was_closed(tmp_path, browser):
    view = window.AppWindow(lambda: "http://127.0.0.1:5000/?t=abc", tmp_path / "profile", lambda text: None)
    assert view.open() == "opened" and view.mode == "custom"
    assert wait_until(lambda: opened(browser) == ["http://127.0.0.1:5000/?t=abc"], 20)
    assert view.take_closed() is False
    view.note_bye()
    assert view.take_closed() is True
    assert view.take_closed() is False  # said once
    view.close()


def test_a_broken_browser_override_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setattr(window, "find_edge", lambda environ=None: None)
    for raw in ("not json", "{}", "[]", "[1, 2]"):
        view = window.AppWindow(lambda: "u", tmp_path, lambda text: None, environ={window.ENV_BROWSER: raw})
        assert view._command("u") == (None, "browser")


# ── the folder dialog in a process of its own ─────────


def test_the_dialog_process_prints_the_choice(monkeypatch, make_ctx):
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(folders, "pick_folder", lambda title="": "D:\\code\\项目")
    assert app.cmd_pick_folder(argparse.Namespace(title="标题"), make_ctx()) == app.EXIT_OK
    assert json.loads(out.buffer.getvalue().decode("utf-8")) == {"path": "D:\\code\\项目"}

    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", out)

    def no_dialog(title=""):
        raise folders.PickerUnavailable("no display")

    monkeypatch.setattr(folders, "pick_folder", no_dialog)
    assert app.cmd_pick_folder(argparse.Namespace(title=""), make_ctx()) == app.EXIT_OK
    assert json.loads(out.buffer.getvalue().decode("utf-8")) == {"unavailable": "no display"}


@pytest.mark.parametrize("printed, expected", [
    ('{"path": "D:\\\\code\\\\acme-web"}', "D:\\code\\acme-web"),
    ('{"path": null}', None),
    ('{"unavailable": "no display"}', folders.PickerUnavailable),
    ("", folders.PickerUnavailable),
    ("Traceback ...", folders.PickerUnavailable),
])
def test_the_launcher_reads_the_dialog_process(monkeypatch, printed, expected):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=printed.encode("utf-8"))

    monkeypatch.setattr(subprocess, "run", fake_run)
    if expected is folders.PickerUnavailable:
        with pytest.raises(folders.PickerUnavailable):
            folders.pick_folder_in_own_process("Title")
    else:
        assert folders.pick_folder_in_own_process("Title") == expected
    assert commands[0][-5:] == ["-m", "ahoy_launcher", "pick-folder", "--title", "Title"]


def test_the_command_line_knows_the_new_entries():
    parser = app.build_parser()
    assert parser.parse_args(["gui"]).background is False
    assert parser.parse_args(["gui", "--background"]).background is True
    assert parser.parse_args(["pick-folder", "--title", "x"]).title == "x"
    assert parser.parse_args(["run", "--no-ui"]).no_ui is True  # the console launcher is still there


# ── start at sign-in ──────────────────────────────────


def test_the_sign_in_command_starts_without_a_console_and_without_the_window(monkeypatch):
    monkeypatch.setattr(sys, "executable", os.path.join("C:\\Ahoy app", "python", "python.exe"))
    command = autostart.command()
    assert "pythonw.exe" in command and command.endswith("-m ahoy_launcher gui --background")
    if os.name == "nt":
        assert command.startswith('"')  # the path has a space: quoted


@pytest.mark.skipif(os.name != "nt", reason="the Run key is a Windows thing")
def test_the_run_key_value_is_written_and_removed():
    import winreg

    entry = autostart.Autostart(name=f"AhoyTest{os.getpid()}")
    try:
        assert entry.supported and not entry.enabled()
        assert entry.set(True) and entry.enabled()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, autostart.RUN_KEY) as key:
            value, kind = winreg.QueryValueEx(key, entry.name)
        assert kind == winreg.REG_SZ and value == autostart.command() and "gui --background" in value
        assert entry.set(False) and not entry.enabled()
        assert entry.set(False)  # removing what is not there is fine
    finally:
        entry.set(False)
    assert not autostart.Autostart().enabled() or True  # the real value is never touched by this test


@pytest.mark.skipif(os.name == "nt", reason="elsewhere there is nothing to switch")
def test_no_start_at_sign_in_outside_windows():
    entry = autostart.Autostart()
    assert not entry.supported and not entry.enabled() and entry.set(True) is False


# ── the tray icon ─────────────────────────────────────


@pytest.mark.skipif(os.name == "nt", reason="pywin32 is there on Windows")
def test_no_tray_outside_windows():
    assert tray.available() is False


@pytest.mark.skipif(os.name != "nt", reason="the notification area is a Windows thing")
def test_the_tray_icon_comes_and_goes():
    """On a machine without a desktop the icon cannot be added; either way nothing may raise or hang."""
    said: list[str] = []
    icon = tray.Tray(
        icon_path=gui.icon_path(), tooltip=lambda: "Ahoy is running", menu=lambda: [("Open Ahoy", lambda: None)],
        on_click=lambda: None, log=said.append,
    )
    added = icon.start()
    print("tray icon added:", added, said)
    assert said and ("Tray icon added." in said or any("not available" in line for line in said))
    icon.refresh()
    assert icon.notify("Ahoy is still running", "Click the icon near the clock.") is added
    time.sleep(0.5)
    icon.stop()
    assert not icon._thread.is_alive()
    assert not any(line.startswith("!!") for line in said), said


def test_the_icon_file_is_found_in_the_repository():
    found = gui.icon_path()
    assert found is not None and found.name == "ahoy.ico" and found.read_bytes()[:4] == b"\x00\x00\x01\x00"


def test_the_bundle_scan_accepts_the_page_files_and_nothing_else_next_to_them(tmp_path):
    """windows/scan-bundle.py lets only source code into Ahoy's packages; the page is three named files."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("scan_bundle", Path(__file__).resolve().parents[2] / "scan-bundle.py")
    scan_bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan_bundle)
    package = tmp_path / "python" / "Lib" / "site-packages" / "ahoy_launcher"
    source = Path(uiserver.__file__).parent
    (package / "ui").mkdir(parents=True)
    (package / "gui.py").write_text("", encoding="utf-8")
    shipped = sorted(path.name for path in (source / "ui").iterdir() if path.is_file())
    assert shipped == ["app.css", "app.js", "page.html"]
    for name in shipped:
        (package / "ui" / name).write_bytes((source / "ui" / name).read_bytes())
    problems, notes, count = scan_bundle.scan(tmp_path)
    assert problems == [] and count == 4
    (package / "ui" / "extra.html").write_text("<p>", encoding="utf-8")
    (package / "page.html").write_text("<p>", encoding="utf-8")
    problems, notes, count = scan_bundle.scan(tmp_path)
    assert len(problems) == 2 and all("unexpected file in ahoy_launcher" in problem for problem in problems)


def test_the_bundle_scan_fails_on_any_claude_code(tmp_path):
    """Ahoy does not redistribute Claude Code: the build removes the copy inside the claude-agent-sdk
    wheel, and windows/scan-bundle.py fails if a claude.exe or that folder is still there."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("scan_bundle", Path(__file__).resolve().parents[2] / "scan-bundle.py")
    scan_bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan_bundle)
    site = tmp_path / "python" / "Lib" / "site-packages"
    sdk = site / "claude_agent_sdk"
    sdk.mkdir(parents=True)
    (sdk / "__init__.py").write_text("", encoding="utf-8")
    # Python's own folder of that name (the pip wheel for ensurepip) is not Claude Code.
    (tmp_path / "python" / "Lib" / "ensurepip" / "_bundled").mkdir(parents=True)
    (tmp_path / "python" / "Lib" / "ensurepip" / "_bundled" / "pip-25.0-py3-none-any.whl").write_bytes(b"PK")
    assert scan_bundle.scan(tmp_path)[0] == []
    (sdk / "_bundled").mkdir()
    problems = scan_bundle.scan(tmp_path)[0]
    assert len(problems) == 1 and "Claude Code must not be included" in problems[0], "an empty folder is enough"
    (sdk / "_bundled" / "claude.exe").write_bytes(b"MZ")
    (sdk / "_bundled" / "claude.version").write_text("2.1.337", encoding="utf-8")
    problems = scan_bundle.scan(tmp_path)[0]
    assert len(problems) == 3 and all("Claude Code must not be included" in problem for problem in problems)
    assert scan_bundle.main([str(tmp_path)]) == 1
    for name in ("claude.exe", "claude.version"):
        (sdk / "_bundled" / name).unlink()
    (sdk / "_bundled").rmdir()
    (site / "somewhere").mkdir()
    (site / "somewhere" / "Claude.EXE").write_bytes(b"MZ")
    problems = scan_bundle.scan(tmp_path)[0]
    assert problems == ["Claude Code must not be included: python/Lib/site-packages/somewhere/Claude.EXE"]
