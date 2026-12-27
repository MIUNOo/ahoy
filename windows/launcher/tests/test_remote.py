# SPDX-License-Identifier: AGPL-3.0-only
"""The remote service next to the other two: started, watched, named in the pairing code, never required."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path

import pytest

from ahoy_launcher import agents, app, control, envfile, procs, remote
from conftest import TOKEN, pid_alive, wait_until
from test_pairpage import modules_from_svg
from voice_gateway import iroh_bridge, pair, qr

ID = "ab" * 32
RELAY = "https://relay.example.com"
FAKE = procs.ServiceSpec("iroh-bridge", "remote service", "ahoy_fake_service bridge")


@pytest.fixture
def with_remote(fake_services, monkeypatch):
    monkeypatch.setattr(procs, "REMOTE_SPEC", FAKE)
    return fake_services


@pytest.fixture
def controller(paths, with_remote, make_ctx):
    found = control.Controller(make_ctx(detect=lambda *a: [agents.AgentReport("codex", agents.MISSING)]))
    found.start_worker()
    yield found
    found.shutdown()


def write_status(paths, **values) -> None:
    file = iroh_bridge.status_path(paths.root)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps({"endpoint_id": ID, "relay_url": "", "online": True, "pid": os.getpid(), **values}),
                    encoding="utf-8")


def rows(link: pair.PairingLink) -> list[str]:
    return ["".join("1" if cell else "0" for cell in row) for row in qr.encode(link.url, level="M").modules]


def test_the_real_module_is_what_gets_started():
    assert procs.REMOTE_SPEC.module == "voice_gateway.iroh_bridge"
    assert importlib.util.find_spec(procs.REMOTE_SPEC.module) is not None
    assert procs.REMOTE_SPEC not in procs.SERVICE_SPECS


def test_the_status_file_counts_only_while_its_process_lives(paths):
    assert remote.peer(paths) is None and remote.state(paths) == remote.OFF
    write_status(paths)
    assert remote.peer(paths) == remote.Peer(ID, None) and remote.state(paths) == remote.ONLINE
    write_status(paths, online=False, relay_url=RELAY)
    assert remote.peer(paths) == remote.Peer(ID, RELAY) and remote.state(paths) == remote.STARTING
    for broken in ({"pid": 2 ** 22 + 12345}, {"pid": "7"}, {"endpoint_id": ""}, {"endpoint_id": "nonsense"}):
        write_status(paths, **broken)
        assert remote.peer(paths) is None, broken
    iroh_bridge.status_path(paths.root).write_text("{half", encoding="utf-8")
    assert remote.peer(paths) is None and remote.state(paths) == remote.OFF


def test_the_window_starts_it_and_the_code_carries_the_id(controller, paths, with_remote):
    envfile.set_values(paths.env_file, {"IROH_RELAY_URL": RELAY})
    controller.request("start")
    assert wait_until(lambda: controller.phase == "running", 40), controller.status()
    assert wait_until(lambda: controller.status()["remote"] == "online", 20)
    services = procs.read_state(paths)["services"]
    assert sorted(services) == ["iroh-bridge", "task-server", "ws-gateway"]
    code = controller.pairing()
    assert code["ok"] and code["remote"] is True
    assert code["rows"] == rows(pair.PairingLink("192.168.1.20", with_remote["ws"], TOKEN, ID, RELAY))
    assert ID not in json.dumps(controller.status())

    controller.request("stop")
    assert wait_until(lambda: controller.phase == "stopped", 30)
    assert wait_until(lambda: not any(pid_alive(pid) for pid in services.values()), 10)
    assert controller.status()["remote"] == "off"
    assert not iroh_bridge.status_path(paths.root).exists()
    assert "The remote service stopped." in controller.ctx.console.text


@pytest.mark.parametrize("mode", ["refuse", "die"])
def test_without_it_everything_works_as_before(controller, paths, with_remote, mode):
    envfile.set_values(paths.env_file, {"FAKE_BRIDGE_MODE": mode})
    controller.request("start")
    assert wait_until(lambda: controller.phase == "running", 40)
    assert wait_until(lambda: "!! The remote service" in controller.ctx.console.text, 20)
    status = controller.status()
    assert status["phase"] == "running" and status["failures"] == [] and status["remote"] == "off"
    code = controller.pairing()
    assert code["remote"] is False
    assert code["rows"] == rows(pair.PairingLink("192.168.1.20", with_remote["ws"], TOKEN))
    assert wait_until(lambda: sorted(procs.read_state(paths)["services"]) == ["task-server", "ws-gateway"], 5)
    retries = "Starting it again" in controller.ctx.console.text
    assert retries is (mode == "die"), "a configuration problem is not tried again"


def test_a_crash_is_followed_by_a_new_start_and_the_others_keep_running(controller, paths, monkeypatch):
    monkeypatch.setattr(remote, "RESTART_SECONDS", (0.2,))
    controller.request("start")
    assert wait_until(lambda: controller.status()["remote"] == "online", 40)
    before = procs.read_state(paths)["services"]
    procs.kill_tree(before["iroh-bridge"])
    assert wait_until(lambda: procs.read_state(paths)["services"].get("iroh-bridge")
                      not in (None, before["iroh-bridge"]), 20)
    after = procs.read_state(paths)["services"]
    assert after["task-server"] == before["task-server"] and after["ws-gateway"] == before["ws-gateway"]
    assert controller.phase == "running"
    assert wait_until(lambda: controller.status()["remote"] == "online", 20)


def test_the_pauses_between_tries_grow_and_start_over_after_a_steady_run(paths, monkeypatch):
    now = [0.0]

    class Dead:
        spec, exit_code, pid = FAKE, 1, 1

        def alive(self):
            return False

    started = []
    monkeypatch.setattr(procs, "REMOTE_SPEC", FAKE)
    monkeypatch.setattr(procs, "start_service", lambda *a, **k: started.append(now[0]) or Dead())
    service = remote.RemoteService(paths, version="0", build="0", clock=lambda: now[0])
    service.start(None)
    pauses = []
    for _ in range(6):
        assert service.poll(None, lambda text: None) is True
        gone = now[0]
        while not service.processes():
            now[0] += 1
            service.poll(None, lambda text: None)
        pauses.append(now[0] - gone)
    assert pauses == [5, 15, 60, 300, 300, 300]
    now[0] += remote.STEADY_SECONDS
    said = []
    service.poll(None, said.append)
    assert "in 5 seconds" in said[0]


def test_the_console_launcher_waits_for_the_id_before_the_first_code(paths, project, with_remote, make_ctx, tmp_path,
                                                                    monkeypatch):
    home = tmp_path / "users" / "alice"
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    ctx = make_ctx()
    seen = {}

    def watch(_ctx):
        seen["page"] = modules_from_svg(paths.pairing_page.read_text(encoding="utf-8"))
        seen["services"] = procs.read_state(paths)["services"]
        return app.EXIT_OK

    monkeypatch.setattr(app, "_watch", watch)
    args = argparse.Namespace(command="run", no_ui=True, folder=[str(project)], confirm_broad=False, no_browser=True)
    assert app.cmd_run(args, ctx) == app.EXIT_OK, ctx.console.text
    expected = rows(pair.PairingLink("192.168.1.20", with_remote["ws"], TOKEN, ID))
    assert seen["page"] == {(x, y) for y, row in enumerate(expected) for x, cell in enumerate(row) if cell == "1"}
    assert "away from home through the remote service" in ctx.console.text
    assert not any(pid_alive(pid) for pid in seen["services"].values()) and len(seen["services"]) == 3


def test_the_bundle_scan_knows_the_iroh_wheel(tmp_path):
    spec = importlib.util.spec_from_file_location("scan_bundle", Path(__file__).resolve().parents[2] / "scan-bundle.py")
    scan_bundle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(scan_bundle)
    site = tmp_path / "python" / "Lib" / "site-packages"
    licences = site / "iroh-1.2.0.dist-info" / "licenses"
    licences.mkdir(parents=True)
    (site / "iroh").mkdir()
    for name in scan_bundle.IROH_FILES:
        (site / "iroh" / name).write_bytes(b"")
    for name in scan_bundle.IROH_LICENCES:
        (licences / name).write_bytes(b"")
    assert scan_bundle.scan(tmp_path)[0] == []
    (site / "iroh" / "iroh_ffi.dll").unlink()
    (licences / "LICENSE-MIT").unlink()
    (site / "iroh" / "extra.exe").write_bytes(b"")
    (site / "iroh-status.json").write_text("{}", encoding="utf-8")
    (site / "iroh.key").write_bytes(b"k" * 32)
    assert len(scan_bundle.scan(tmp_path)[0]) == 5
