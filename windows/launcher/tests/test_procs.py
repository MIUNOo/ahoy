# SPDX-License-Identifier: AGPL-3.0-only
"""Starting, stopping and never leaving a process behind. Real processes, stand-in services."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

from ahoy_launcher import envfile, procs
from conftest import FAKES, TOKEN, free_port, pid_alive, wait_until

SRC = Path(__file__).resolve().parents[1] / "src"


def start_fake(paths, role: str, job=None) -> procs.Service:
    spec = procs.ServiceSpec(f"fake-{role}", f"fake {role}", "ahoy_fake_service")
    env = dict(os.environ, PYTHONPATH=str(FAKES))
    return procs.start_service(
        paths, spec, version="0.1.0", build="1", job=job,
        argv=[sys.executable, "-m", "ahoy_fake_service", role], base_env=env,
    )


@pytest.fixture
def env_file(paths):
    ports = {"task": free_port(), "ws": free_port()}
    envfile.set_values(paths.env_file, {
        "WS_AUTH_TOKEN": TOKEN, "WS_PORT": str(ports["ws"]), "TASK_SERVER_PORT": str(ports["task"]),
        "ALLOWED_DIRS": "",
    })
    return ports


def test_only_one_launcher_at_a_time(paths):
    first, second = procs.SingleInstance(paths.lock), procs.SingleInstance(paths.lock)
    assert first.acquire() and first.acquire()
    assert not second.acquire()
    assert procs.is_running(paths)
    first.release()
    assert not procs.is_running(paths)
    assert second.acquire()
    second.release()


def test_the_lock_is_seen_by_another_process_and_dropped_when_the_holder_dies(paths):
    holder = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(SRC)!r})
            from pathlib import Path
            from ahoy_launcher import procs
            lock = procs.SingleInstance(Path({str(paths.lock)!r}))
            print("held" if lock.acquire() else "refused", flush=True)
            time.sleep(600)
        """)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        assert procs.is_running(paths)
        assert not procs.SingleInstance(paths.lock).acquire()
    finally:
        holder.kill()  # no chance to release anything
        holder.wait()
    assert wait_until(lambda: not procs.is_running(paths), 10)


def test_services_get_their_settings_folder_and_stop_cleanly(paths, env_file):
    services = [start_fake(paths, "task"), start_fake(paths, "gateway")]
    try:
        assert wait_until(lambda: procs.task_health(env_file["task"]) is not None)
        assert wait_until(lambda: procs.port_open("127.0.0.1", env_file["ws"]))
        assert procs.task_health(env_file["task"])["allowed_dirs"] == 0
    finally:
        result = procs.stop_services(services)
    assert result == {"fake-task": "clean", "fake-gateway": "clean"}
    assert not any(pid_alive(s.pid) for s in services)
    assert "stopped cleanly" in paths.log_file("fake-task").read_text(encoding="utf-8")
    assert not procs.port_open("127.0.0.1", env_file["ws"])


def test_a_service_that_ignores_the_request_is_ended_with_its_children(paths, env_file):
    with open(paths.env_file, "a", encoding="utf-8") as handle:
        handle.write("FAKE_GATEWAY_MODE=stubborn\nFAKE_TASK_MODE=child\n")
    job = procs.KillOnCloseJob()
    services = [start_fake(paths, "task", job), start_fake(paths, "gateway", job)]
    try:
        assert wait_until(lambda: (paths.root / "task.child.pid").is_file() and (paths.root / "gateway.pid").is_file())
        grandchild = int((paths.root / "task.child.pid").read_text())
        assert pid_alive(grandchild)
    finally:
        result = procs.stop_services(services, job, grace=2.0)
        job.close()
    assert result["fake-gateway"] == "forced"
    assert result["fake-task"] == "clean"
    assert wait_until(lambda: not any(pid_alive(s.pid) for s in services), 10)
    if os.name == "nt":
        # The job ends what a cleanly stopped service left running.
        assert wait_until(lambda: not pid_alive(grandchild), 10)
    else:
        procs.kill_tree(grandchild)


def test_early_output_goes_to_the_start_log(paths, env_file):
    with open(paths.env_file, "a", encoding="utf-8") as handle:
        handle.write("FAKE_TASK_MODE=die\n")
    service = start_fake(paths, "task")
    assert service.process.wait(timeout=20) == 1
    assert procs.tail(paths.start_log_file("fake-task")) == ["fake early failure on stderr"]
    lines = procs.tail(paths.log_file("fake-task"), hide=(TOKEN,))
    assert any("10048" in line for line in lines)
    assert TOKEN not in "\n".join(lines) and "token=***" in "\n".join(lines)
    assert procs.stop_services([service]) == {"fake-task": "gone"}


@pytest.mark.skipif(os.name != "nt", reason="job objects are a Windows mechanism")
def test_when_the_launcher_is_killed_windows_ends_the_services_and_their_children(paths, env_file):
    with open(paths.env_file, "a", encoding="utf-8") as handle:
        handle.write("FAKE_TASK_MODE=child\n")
    launcher = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import os, sys, time
            sys.path.insert(0, {str(SRC)!r})
            from pathlib import Path
            from ahoy_launcher import procs
            from ahoy_launcher.paths import Paths
            paths = Paths(Path({str(paths.root)!r}))
            job = procs.KillOnCloseJob()
            assert job.active
            spec = procs.ServiceSpec("fake-task", "fake task", "ahoy_fake_service")
            service = procs.start_service(
                paths, spec, version="0", build="0", job=job,
                argv=[sys.executable, "-m", "ahoy_fake_service", "task"],
                base_env=dict(os.environ, PYTHONPATH={str(FAKES)!r}),
            )
            print(service.pid, flush=True)
            time.sleep(600)
        """)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        service_pid = int(launcher.stdout.readline())
        assert wait_until(lambda: (paths.root / "task.child.pid").is_file())
        grandchild = int((paths.root / "task.child.pid").read_text())
        assert pid_alive(service_pid) and pid_alive(grandchild)
    finally:
        launcher.kill()  # like ending it in Task Manager: nothing in the launcher runs any more
        launcher.wait()
    assert wait_until(lambda: not pid_alive(service_pid) and not pid_alive(grandchild), 15)


def test_stop_request_when_nothing_runs(paths):
    assert procs.request_stop(paths, timeout=1) == "not_running"
    assert not paths.stop_request.exists()


def test_stop_request_is_picked_up_by_the_running_launcher(paths):
    lock = procs.SingleInstance(paths.lock)
    assert lock.acquire()
    seen = threading.Event()

    def launcher() -> None:
        wait_until(lambda: procs.take_request(paths.stop_request), 20)
        seen.set()
        lock.release()

    thread = threading.Thread(target=launcher)
    thread.start()
    try:
        assert procs.request_stop(paths, timeout=20) == "stopped"
        assert seen.is_set()
    finally:
        thread.join()


def test_a_launcher_that_does_not_react_is_ended(paths):
    stuck = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(SRC)!r})
            from pathlib import Path
            from ahoy_launcher import procs
            from ahoy_launcher.paths import Paths
            paths = Paths(Path({str(paths.root)!r}))
            lock = procs.SingleInstance(paths.lock)
            assert lock.acquire()
            procs.write_state(paths, [])
            print("ready", flush=True)
            time.sleep(600)
        """)],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert stuck.stdout.readline().strip() == "ready"
        assert procs.request_stop(paths, timeout=1.0) == "forced"
        assert stuck.wait(timeout=15) != 0
        assert not procs.is_running(paths)
    finally:
        stuck.kill()
        stuck.wait()


def test_state_round_trip_and_requests(paths):
    procs.write_state(paths, [], {"ws_port": 8092})
    state = procs.read_state(paths)
    assert state["launcher_pid"] == os.getpid() and state["ws_port"] == 8092 and state["services"] == {}
    procs.leave_request(paths.restart_request)
    assert procs.take_request(paths.restart_request) is True
    assert procs.take_request(paths.restart_request) is False
    procs.clear_state(paths)
    assert procs.read_state(paths) == {}


def test_probe_host():
    assert procs.probe_host("0.0.0.0") == "127.0.0.1"
    assert procs.probe_host("") == "127.0.0.1"
    assert procs.probe_host("192.168.1.20") == "192.168.1.20"
    assert not procs.port_open("127.0.0.1", free_port(), timeout=0.5)


def test_pid_alive():
    assert procs.pid_alive(os.getpid())
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    assert wait_until(lambda: not procs.pid_alive(child.pid), 10)
    assert not procs.pid_alive(0)
