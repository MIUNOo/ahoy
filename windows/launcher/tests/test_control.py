# SPDX-License-Identifier: AGPL-3.0-only
"""The state behind the window: services, folders, agents, phone. Stand-in services, no window."""

from __future__ import annotations

import importlib.util
import inspect
import json
import socket
from pathlib import Path

import pytest

from ahoy_launcher import agents, control, envfile, folders, procs
from conftest import TOKEN, pid_alive, wait_until

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture
def home(tmp_path, monkeypatch):
    fake = tmp_path / "users" / "alice"
    (fake / "Documents").mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake))
    return fake


class Chooser:
    """Stands in for the folder dialog: returns what the test put in ``next``."""

    def __init__(self):
        self.next = None
        self.shown = 0

    def __call__(self):
        self.shown += 1
        if isinstance(self.next, Exception):
            raise self.next
        return self.next


@pytest.fixture
def chooser():
    return Chooser()


@pytest.fixture
def controller(paths, fake_services, make_ctx, chooser, home):
    found = control.Controller(make_ctx(picker=chooser, detect=lambda *a: [
        agents.AgentReport("claude", agents.CONNECTED, path="C:\\bin\\claude.exe", version="2.1.0"),
        agents.AgentReport("codex", agents.MISSING, install=("npm install -g @openai/codex",)),
    ]))
    found.start_worker()
    yield found
    found.shutdown()


def running(controller) -> bool:
    return wait_until(lambda: controller.phase == "running", 40)


def stored_folders(paths) -> list[str]:
    return folders.split(envfile.read(paths.env_file).get("ALLOWED_DIRS", ""))


def health(port: int) -> dict:
    return procs.task_health(port) or {}


# ── start, stop, failures ─────────────────────────────


def test_start_then_stop_then_start_again(controller, paths, fake_services):
    assert controller.phase == "stopped"
    assert controller.request("start")
    assert controller.phase == "starting"  # at once, before the services answer
    assert running(controller), controller.status()
    pids = list(procs.read_state(paths)["services"].values())
    assert len(pids) == 2 and all(pid_alive(pid) for pid in pids)
    assert not controller.request("start")  # already running

    assert controller.request("stop")
    assert wait_until(lambda: controller.phase == "stopped", 30)
    assert wait_until(lambda: not any(pid_alive(pid) for pid in pids), 10)
    assert procs.read_state(paths)["services"] == {}
    assert not controller.quit_event.is_set()  # Stop is not Quit

    assert controller.request("start")
    assert running(controller)
    status = controller.status()
    assert status["failures"] == [] and status["ports"] == {"task": fake_services["task"], "gateway": fake_services["ws"]}
    json.dumps(status)


def test_a_service_that_dies_while_starting_is_named_with_its_log(controller, paths, fake_services):
    (paths.data / "console_token").write_text("console-" + "k" * 40, encoding="utf-8")
    envfile.set_values(paths.env_file, {"FAKE_GATEWAY_MODE": "die"})
    controller.request("start")
    assert wait_until(lambda: controller.phase == "failed", 40)
    status = controller.status()
    failure = status["failures"][0]
    assert failure["kind"] == "exited" and failure["service"] == "ws-gateway" and failure["code"] == 1
    assert failure["port"] == fake_services["ws"] and failure["port_hint"] is True
    text = json.dumps(status)
    assert "10048" in text and "fake early failure on stderr" in text  # both log files
    assert TOKEN not in text and "token=***" in text
    assert [log["file"] for log in failure["logs"]] == ["ws-gateway.log", "ws-gateway.start.log"]
    assert procs.read_state(paths)["services"] == {}  # the other service was stopped too

    envfile.set_values(paths.env_file, {"FAKE_GATEWAY_MODE": ""})
    assert controller.request("start")  # Retry
    assert running(controller)
    assert controller.status()["failures"] == []


def test_a_busy_port_is_named_before_anything_starts(controller, paths, fake_services):
    with socket.socket() as squatter:
        squatter.bind(("127.0.0.1", fake_services["task"]))
        squatter.listen(1)
        controller.request("start")
        assert wait_until(lambda: controller.phase == "failed", 20)
    failure = controller.status()["failures"][0]
    assert failure == {"kind": "port", "service": "task-server", "port": fake_services["task"], "logs": [],
                       "port_hint": False}
    assert procs.read_state(paths).get("services", {}) == {}


def test_a_service_that_dies_later_is_noticed(controller, paths):
    controller.request("start")
    assert running(controller)
    task_pid = procs.read_state(paths)["services"]["task-server"]
    procs.kill_tree(task_pid)
    assert wait_until(lambda: controller.phase == "failed", 20)
    failure = controller.status()["failures"][0]
    assert failure["kind"] == "died" and failure["service"] == "task-server"
    assert procs.read_state(paths)["services"] == {}


def test_stop_while_starting(controller, paths, monkeypatch):
    monkeypatch.setattr(procs, "task_health", lambda port, timeout=3.0: None)  # never ready
    controller.request("start")
    assert wait_until(lambda: len(procs.read_state(paths).get("services", {})) == 2, 20)
    pids = list(procs.read_state(paths)["services"].values())
    controller.request("stop")
    assert wait_until(lambda: controller.phase == "stopped", 30)
    assert wait_until(lambda: not any(pid_alive(pid) for pid in pids), 10)


def test_quit_stops_the_services(controller, paths):
    controller.request("start")
    assert running(controller)
    pids = list(procs.read_state(paths)["services"].values())
    controller.request("quit")
    assert controller.quit_event.wait(30)
    assert not any(pid_alive(pid) for pid in pids)


def test_requests_left_by_other_entries(controller, paths):
    shown = []
    controller.on_show = lambda: shown.append(True)
    controller.request("start")
    assert running(controller)
    procs.leave_request(paths.show_request)  # a second start of "Ahoy"
    assert wait_until(lambda: shown == [True], 10)
    assert not paths.show_request.exists()
    procs.leave_request(paths.stop_request)  # "ahoy stop", the uninstaller
    assert controller.quit_event.wait(30)
    assert controller.ctx.services == []


# ── folders ───────────────────────────────────────────


def test_adding_means_the_dialog_and_nothing_else():
    """No method of the controller takes a folder to add."""
    assert list(inspect.signature(control.Controller.pick_folder).parameters) == ["self"]
    assert list(inspect.signature(control.Controller.confirm_pending).parameters) == ["self"]
    for name, member in inspect.getmembers(control.Controller, inspect.isfunction):
        if name.startswith("_") or name in ("remove_folder", "request", "set_autostart", "log", "shutdown",
                                                "session_detail", "session_decide", "session_stop", "focus_session",
                                                "set_notify"):  # ids of sessions and switches, not folders
            continue
        assert list(inspect.signature(member).parameters) == ["self"], name


def test_a_folder_from_the_dialog_is_added_and_the_services_restart(controller, paths, project, chooser, fake_services):
    controller.request("start")
    assert running(controller)
    assert health(fake_services["task"])["allowed_dirs"] == 0
    chooser.next = str(project)
    assert controller.pick_folder() == {"result": "added"}
    assert stored_folders(paths) == [str(project.resolve())]
    assert controller.phase == "restarting" and controller.status()["reason"] == "folders"
    assert wait_until(lambda: controller.phase == "running" and health(fake_services["task"]).get("allowed_dirs") == 1, 40)
    status = controller.status()
    assert status["folders"] == [{"path": str(project.resolve()), "ok": True, "code": ""}]
    assert status["notice"] is None and status["checklist"]["folder"] is True

    chooser.next = str(project)
    assert controller.pick_folder() == {"result": "exists"}
    assert controller.status()["notice"] == {"kind": "exists", "path": str(project.resolve())}
    assert controller.dismiss_notice() and controller.status()["notice"] is None


def test_cancelling_the_dialog_changes_nothing(controller, paths, chooser):
    chooser.next = None
    assert controller.pick_folder() == {"result": "cancelled"}
    assert stored_folders(paths) == [] and controller.status()["notice"] is None
    assert controller.phase == "stopped"  # nothing was started or restarted


def test_refused_folders_are_explained_and_not_stored(controller, paths, chooser, home, tmp_path):
    refused = {
        str(home): "path_is_home_or_above",
        str(tmp_path / "does-not-exist"): "path_missing",
        str(Path(home.anchor)): "path_is_root",
    }
    for folder, code in refused.items():
        chooser.next = folder
        assert controller.pick_folder() == {"result": "refused"}, folder
        notice = controller.status()["notice"]
        assert notice["kind"] == "refused" and notice["code"] == code, notice
        assert stored_folders(paths) == []
        assert f"reason_{code}" in __import__("ahoy_launcher.strings").strings.EN


def test_a_folder_the_settings_file_cannot_hold_is_refused(controller, paths, chooser, tmp_path):
    odd = tmp_path / "work" / "app #2"
    odd.mkdir(parents=True)
    chooser.next = str(odd)
    assert controller.pick_folder() == {"result": "refused"}
    assert controller.status()["notice"]["code"] == "not_storable"
    assert stored_folders(paths) == []


def test_a_wide_folder_waits_for_a_second_yes(controller, paths, chooser, home):
    documents = home / "Documents"
    chooser.next = str(documents)
    assert controller.pick_folder() == {"result": "broad"}
    assert stored_folders(paths) == []  # not yet
    assert controller.status()["notice"] == {"kind": "broad", "path": str(documents.resolve())}
    assert controller.dismiss_notice() and controller.status()["notice"]["kind"] == "broad"  # not waved away by OK

    assert controller.cancel_pending() == {"result": "ok"}
    assert controller.status()["notice"] is None and stored_folders(paths) == []
    assert controller.confirm_pending() == {"result": "nothing"}  # nothing is waiting any more
    assert stored_folders(paths) == []

    chooser.next = str(documents)
    controller.pick_folder()
    assert controller.confirm_pending() == {"result": "added"}
    assert stored_folders(paths) == [str(documents.resolve())]


def test_a_second_yes_without_a_dialog_adds_nothing(controller, paths):
    assert controller.confirm_pending() == {"result": "nothing"}
    assert stored_folders(paths) == []


def test_the_second_yes_expires(paths, fake_services, make_ctx, chooser, home):
    now = [100.0]
    found = control.Controller(make_ctx(picker=chooser), clock=lambda: now[0])
    chooser.next = str(home / "Documents")
    assert found.pick_folder() == {"result": "broad"}
    now[0] += control.PENDING_SECONDS + 1
    assert found.status()["notice"] == {"kind": "expired"}
    assert found.confirm_pending() == {"result": "nothing"}
    assert stored_folders(paths) == []


def test_the_wide_folder_is_checked_again_at_the_second_yes(controller, paths, chooser, home):
    documents = home / "Documents"
    chooser.next = str(documents)
    controller.pick_folder()
    documents.rmdir()
    assert controller.confirm_pending() == {"result": "refused"}
    assert stored_folders(paths) == []


def test_another_dialog_cannot_be_opened_while_one_is_open(controller, chooser):
    answers = []

    def slow():
        answers.append(controller.pick_folder())  # asked again while the dialog is "open"
        return None

    controller.ctx.picker = slow
    assert controller.pick_folder() == {"result": "cancelled"}
    assert answers == [{"result": "busy"}]


def test_no_dialog_on_this_machine(controller, paths, chooser):
    chooser.next = folders.PickerUnavailable("no display")
    assert controller.pick_folder() == {"result": "no_dialog"}
    assert controller.status()["notice"] == {"kind": "no_dialog"}
    assert stored_folders(paths) == []


def test_remove_only_what_is_in_the_list(controller, paths, project, chooser, tmp_path, fake_services):
    other = tmp_path / "work" / "other"
    other.mkdir()
    for folder in (project, other):
        chooser.next = str(folder)
        controller.pick_folder()
    listed = stored_folders(paths)
    assert len(listed) == 2
    assert controller.remove_folder(str(tmp_path)) == {"result": "unknown"}
    assert controller.remove_folder(listed[0].upper() + "x") == {"result": "unknown"}
    assert controller.remove_folder(None) == {"result": "unknown"}
    assert stored_folders(paths) == listed

    controller.request("start")
    assert running(controller)
    assert controller.remove_folder(listed[0]) == {"result": "removed"}
    assert stored_folders(paths) == [listed[1]]
    assert wait_until(lambda: controller.phase == "running" and health(fake_services["task"]).get("allowed_dirs") == 1, 40)


def test_a_listed_folder_that_went_away_is_marked(controller, paths, project, chooser):
    chooser.next = str(project)
    controller.pick_folder()
    project.rmdir()
    controller._review = None
    assert controller.status()["folders"] == [{"path": str(project.resolve()), "ok": False, "code": "path_missing"}]


# ── agents, phone, the rest ───────────────────────────


def test_agents_are_reported_without_paths_or_accounts(controller):
    assert controller.status()["agents"] is None and controller.status()["agents_checking"] is True
    assert controller.recheck_agents()
    assert wait_until(lambda: controller.status()["agents"] is not None, 10)
    status = controller.status()
    claude, codex = status["agents"]
    assert claude["state"] == "connected" and claude["installed"] and claude["login"] == "claude auth login"
    assert codex["state"] == "missing" and codex["install"] == "npm install -g @openai/codex"
    assert "path" not in claude and "claude.exe" not in json.dumps(status)
    assert status["checklist"]["agent"] and status["checklist"]["agent_title"] == "Claude Code"
    assert status["checklist"]["agent_signed_in"] is True


HANDSHAKE = "10:00:01 [info     ] WS 握手通过                       app={'version': '1.0'} device=abcd1234 peer=%s platform=%s 带设备令牌=False\n"
COLOURED = ("\x1b[2m10:00:01\x1b[0m [\x1b[32m\x1b[1minfo     \x1b[0m] \x1b[1mWS 握手通过                       \x1b[0m "
            "\x1b[36mdevice\x1b[0m=\x1b[35mabcd1234\x1b[0m \x1b[36mpeer\x1b[0m=\x1b[35m%s\x1b[0m "
            "\x1b[36mplatform\x1b[0m=\x1b[35m%s\x1b[0m\n")
CLOSED = "10:00:09 [info     ] WS 连接关闭                       peer=%s platform=%s 时长秒=8.0\n"


def append(path: Path, text: str) -> None:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(text)


def test_the_gateway_still_writes_the_lines_the_phone_watch_reads():
    source = (REPO / "voice_gateway" / "src" / "voice_gateway" / "ws_server.py").read_text(encoding="utf-8")
    assert f'"{control.LOG_HANDSHAKE}"' in source and f'"{control.LOG_CLOSED}"' in source
    assert "platform=conn.platform" in source and "peer=conn.peer" in source


def test_gateway_lines_are_understood_with_and_without_colours():
    assert control.parse_gateway_line(HANDSHAKE % ("192.168.1.20:51234", "ios")) == ("open", "192.168.1.20:51234", "ios")
    assert control.parse_gateway_line(COLOURED % ("192.168.1.20:51234", "ios")) == ("open", "192.168.1.20:51234", "ios")
    assert control.parse_gateway_line(CLOSED % ("192.168.1.20:51234", "ios")) == ("close", "192.168.1.20:51234", "ios")
    assert control.parse_gateway_line("10:00:00 [warning  ] WS 鉴权失败 peer=192.168.1.99:5 error=bad\n") is None
    assert control.parse_gateway_line("10:00:00 [info     ] WS 连接建立 peer=192.168.1.20:51234\n") is None


def test_phone_watch_follows_the_log(tmp_path):
    log = tmp_path / "ws-gateway.log"
    append(log, HANDSHAKE % ("192.168.1.20:40000", "ios"))  # from an earlier run
    watch = control.PhoneWatch(log)
    assert watch.history_has_phone()
    watch.follow()
    watch.poll()
    assert watch.phones == 0  # the old line is history, not a connection of this run

    append(log, HANDSHAKE % ("127.0.0.1:50001", "smoke"))
    watch.poll()
    assert watch.phones == 0 and not watch.seen_phone  # not a phone
    append(log, COLOURED % ("192.168.1.20:51234", "ios"))
    append(log, (HANDSHAKE % ("192.168.1.20:51235", "ios"))[:40])  # half a line: not read yet
    watch.poll()
    assert watch.phones == 1 and watch.seen_phone
    append(log, (HANDSHAKE % ("192.168.1.20:51235", "ios"))[40:])
    watch.poll()
    assert watch.phones == 2
    append(log, CLOSED % ("192.168.1.20:51234", "ios") + CLOSED % ("127.0.0.1:50001", "smoke"))
    watch.poll()
    assert watch.phones == 1

    log.write_text(HANDSHAKE % ("192.168.1.20:60000", "ios"), encoding="utf-8")  # a fresh, shorter file
    watch.poll()
    assert watch.phones == 2  # read from its start
    watch.stop()
    assert watch.phones == 0 and not watch.following
    assert not control.PhoneWatch(tmp_path / "missing.log").history_has_phone()


def test_the_window_shows_a_connected_phone_and_remembers_that_one_was_paired(controller, paths):
    controller.request("start")
    assert running(controller)
    status = controller.status()
    assert status["phone"] == {"known": True, "connected": 0, "paired": False}
    assert status["checklist"]["paired"] is False
    append(paths.log_file("ws-gateway"), HANDSHAKE % ("192.168.1.20:51234", "ios"))
    assert wait_until(lambda: controller.status()["phone"]["connected"] == 1, 10)
    assert controller.status()["checklist"]["paired"] is True
    append(paths.log_file("ws-gateway"), CLOSED % ("192.168.1.20:51234", "ios"))
    assert wait_until(lambda: controller.status()["phone"]["connected"] == 0, 10)
    assert controller.status()["phone"]["paired"] is True
    assert control.Prefs(paths.ui_prefs).get("paired_once") is True  # kept for the next run
    controller.request("stop")
    assert wait_until(lambda: controller.phase == "stopped", 30)
    assert controller.status()["phone"] == {"known": False, "connected": 0, "paired": True}


def test_prefs_survive_and_ignore_rubbish(tmp_path):
    path = tmp_path / "ui.json"
    prefs = control.Prefs(path)
    assert not prefs.get("close_notice_shown") and not prefs.get("paired_once")
    prefs.set("close_notice_shown", True)
    prefs.set("unknown", True)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "paired_once": False, "close_notice_shown": True, "notify_approval": True}
    assert control.Prefs(path).get("close_notice_shown")
    path.write_text('{"paired_once": "yes", "close_notice_shown": 1}', encoding="utf-8")
    assert not control.Prefs(path).get("paired_once")
    path.write_text("not json", encoding="utf-8")
    assert not control.Prefs(path).get("close_notice_shown")


class FakeAutostart:
    supported = True

    def __init__(self):
        self.on = False

    def enabled(self):
        return self.on

    def set(self, enabled):
        self.on = enabled
        return True


def test_start_at_sign_in_is_off_until_asked(paths, fake_services, make_ctx):
    auto = FakeAutostart()
    found = control.Controller(make_ctx(), autostart=auto)
    assert found.status()["autostart"] == {"supported": True, "enabled": False}
    assert found.set_autostart(True) == {"result": "ok", "enabled": True}
    assert found.status()["autostart"]["enabled"] is True
    assert found.set_autostart(False) == {"result": "ok", "enabled": False}
    plain = control.Controller(make_ctx())  # not Windows: not offered
    if not plain.autostart.supported:
        assert plain.status()["autostart"] == {"supported": False, "enabled": False}
        assert plain.set_autostart(True)["result"] == "failed"


def test_pairing_needs_running_services(controller):
    assert controller.pairing() == {"ok": False, "error": "stopped"}
    controller.request("start")
    assert running(controller)
    assert controller.pairing()["ok"] is True


def test_pairing_without_a_lan_address(controller, monkeypatch):
    from voice_gateway import pair

    controller.request("start")
    assert running(controller)
    monkeypatch.setattr(pair, "local_ipv4_candidates", lambda: ["203.0.113.7"])
    assert controller.pairing() == {"ok": False, "error": "address"}


def test_open_logs_uses_the_log_folder(paths, fake_services, make_ctx):
    opened = []
    found = control.Controller(make_ctx(), open_folder=lambda path: opened.append(path) or True)
    assert found.open_logs() == {"result": "ok"}
    assert opened == [paths.logs]


# ── the screenshots' made-up data has the real shape ──


def _shape(value):
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items() if key not in ("failures", "notice", "folders", "agents")}
    return type(value).__name__


def test_the_preview_scenes_have_the_shape_of_the_real_status(controller):
    spec = importlib.util.spec_from_file_location("ui_preview", REPO / "windows" / "launcher" / "tools" / "ui_preview.py")
    preview = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preview)
    controller.recheck_agents()
    assert wait_until(lambda: controller.status()["agents"] is not None, 10)
    real = controller.status()
    agent_keys = set(real["agents"][0])
    for name, (status, *_) in preview.SCENES.items():
        assert _shape(status) == _shape(real), name
        for agent in status["agents"] or []:
            assert set(agent) == agent_keys, name
        for folder in status["folders"]:
            assert set(folder) == {"path", "ok", "code"}, name
        for failure in status["failures"]:
            assert {"kind", "service", "port", "logs", "port_hint"} <= set(failure), name
        assert status["phase"] in control.PHASES


# ── the log excerpt of the failure card ───────────────


def test_an_english_window_leaves_out_routine_chinese_log_lines():
    lines = [
        "2026-12-12 20:28:52 [info     ] WS 网关启动                        version=0.9.0",
        "2026-12-12 20:28:52 [info     ] 云端语音（火山）已配置",
        "2026-12-12 20:28:52 [warning  ] Cloud speech is off (no Volcano credentials). / 未配置火山凭据",
        "2026-12-12 20:28:53 [info     ] Uvicorn running on http://127.0.0.1:8091",
        "Traceback (most recent call last):",
        "OSError: [Errno 10048] error while attempting to bind on address ('0.0.0.0', 8092)",
        "2026-12-12 20:28:53 [error    ] 起不来",
    ]
    english = control.log_excerpt(lines, "en")
    assert english == lines[2:]                      # warnings, errors, Python's own lines and English stay
    assert control.log_excerpt(lines, "zh") == lines  # a Chinese window shows the log as it is
    assert control.log_excerpt(["x"] * 40, "en") == ["x"] * control.LOG_LINES


def test_the_failure_card_uses_the_window_language(make_ctx):
    ctx = make_ctx()
    log = ctx.paths.log_file("ws-gateway")
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("x [info     ] WS 网关启动\nx [error    ] OSError: port in use\n", encoding="utf-8")
    english = control.Controller(ctx, lang="en")._tails("ws-gateway")
    chinese = control.Controller(ctx, lang="zh")._tails("ws-gateway")
    assert english[0]["lines"] == ["x [error    ] OSError: port in use"]
    assert len(chinese[0]["lines"]) == 2
