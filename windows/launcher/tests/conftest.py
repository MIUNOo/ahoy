# SPDX-License-Identifier: AGPL-3.0-only
"""Shared fixtures for the launcher's tests. They run on macOS and on Windows."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ahoy_launcher import app, envfile, procs
from ahoy_launcher.paths import BuildInfo, Paths

FAKES = Path(__file__).parent / "fakes"
TOKEN = "test-token-" + "x" * 24


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        done = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"], capture_output=True, text=True, check=False
        )
        return f'"{pid}"' in done.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A finished child that nobody waited for still has a pid: ask ps whether it is a zombie.
    done = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")


def wait_until(probe, seconds: float = 20.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if probe():
            return True
        time.sleep(0.05)
    return False


class ScriptedConsole(app.Console):
    """A console whose answers and key presses come from lists; everything said is kept."""

    def __init__(self, answers=(), keys=(), interactive=True):
        super().__init__(interactive=interactive)
        self.answers = list(answers)
        self.keys = list(keys)
        self.lines: list[str] = []
        self.paused = 0

    def say(self, text: str = "") -> None:
        self.lines.append(text)

    def ask(self, prompt: str) -> str:
        self.lines.append(prompt)
        return self.answers.pop(0) if self.answers else ""

    def pause(self, text: str = "") -> None:
        self.paused += 1

    def key(self):
        return self.keys.pop(0) if self.keys else None

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@pytest.fixture
def paths(tmp_path) -> Paths:
    found = Paths(tmp_path / "ahoy-home")
    found.ensure()
    return found


@pytest.fixture
def project(tmp_path) -> Path:
    folder = tmp_path / "work" / "project"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def fake_services(monkeypatch, paths):
    """The launcher starts the stand-in services, on free ports written to ``.env``."""
    monkeypatch.setenv("PYTHONPATH", str(FAKES))
    monkeypatch.setattr(procs, "interpreter_args", lambda: [sys.executable])
    monkeypatch.setattr(procs, "SERVICE_SPECS", (
        procs.ServiceSpec("task-server", "task service", "ahoy_fake_service task"),
        procs.ServiceSpec("ws-gateway", "gateway", "ahoy_fake_service gateway"),
    ))
    monkeypatch.setattr(procs, "REMOTE_SPEC", None)  # test_remote.py switches a stand-in on
    real_start = procs.start_service

    def start(paths_, spec, **kwargs):
        module, role = spec.module.split()
        return real_start(paths_, spec, argv=[sys.executable, "-m", module, role], **kwargs)

    monkeypatch.setattr(procs, "start_service", start)
    for key in ("WS_PORT", "TASK_SERVER_PORT", "WS_HOST", "WS_AUTH_TOKEN", "TASK_SERVER_HOST", "ALLOWED_DIRS"):
        monkeypatch.delenv(key, raising=False)
    ports = {"task": free_port(), "ws": free_port()}
    envfile.set_values(paths.env_file, {
        "WS_AUTH_TOKEN": TOKEN, "WS_HOST": "0.0.0.0", "WS_PORT": str(ports["ws"]),
        "TASK_SERVER_HOST": "127.0.0.1", "TASK_SERVER_PORT": str(ports["task"]),
    })
    from voice_gateway import pair

    monkeypatch.setattr(pair, "local_ipv4_candidates", lambda: ["192.168.1.20"])
    return ports


@pytest.fixture
def make_ctx(paths):
    def make(console=None, picker=None, **kwargs) -> app.Context:
        return app.Context(
            paths=paths,
            console=console or ScriptedConsole(interactive=False),
            build=BuildInfo("0.1.0", "7", "abc1234"),
            picker=picker or (lambda: None),
            open_browser=False,
            detect=kwargs.pop("detect", lambda *a: []),
            network_category=kwargs.pop("network_category", lambda: "Private"),
            start_timeout=kwargs.pop("start_timeout", 30.0),
            **kwargs,
        )

    return make
