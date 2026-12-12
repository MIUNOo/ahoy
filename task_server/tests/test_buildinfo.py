# SPDX-License-Identifier: AGPL-3.0-only
"""``/health`` 报版本和构建号；自己写日志（2026-12-06，docs/2026-12-06-Mac下载即用设计.md §2.3 / §2.6 / §7.5）。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from private_files import assert_private

from task_server import __version__, buildinfo, servicelog
from task_server.api import ActiveProject, create_app
from task_server.executor import TaskExecutor
from task_server.store import TaskStore

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(tmp_path, monkeypatch):
    workspace = tmp_path / "projects"
    workspace.mkdir()
    store = TaskStore(tmp_path / "tasks.db")
    executor = TaskExecutor(store, allowed_dirs=[workspace], timeout_seconds=5)

    async def idle():
        import asyncio

        await asyncio.Event().wait()

    monkeypatch.setattr(executor, "run_forever", idle)
    monkeypatch.setattr("task_server.api.settings.allowed_dirs", str(workspace), raising=False)
    active = ActiveProject()
    active.set(str(workspace))
    with TestClient(create_app(store, executor, active)) as c:
        yield c


@pytest.fixture(autouse=True)
def _no_build_env(monkeypatch):
    monkeypatch.delenv(buildinfo.ENV_BUILD, raising=False)
    monkeypatch.delenv(buildinfo.ENV_VERSION, raising=False)


class TestHealthVersion:
    def test_defaults(self, client):
        body = client.get("/health").json()
        assert body["version"] == __version__
        assert body["build"] == "dev"
        # 老字段一个不少。
        assert body["ok"] is True and "capabilities" in body

    def test_from_env(self, client, monkeypatch):
        monkeypatch.setenv("AHOY_SERVICE_BUILD", "214")
        monkeypatch.setenv("AHOY_SERVICE_VERSION", "0.9.0")
        body = client.get("/health").json()
        assert (body["version"], body["build"]) == ("0.9.0", "214")

    def test_unsafe_env_is_ignored(self, monkeypatch):
        monkeypatch.setenv("AHOY_SERVICE_BUILD", "a b")
        assert buildinfo.service_info() == {"version": __version__, "build": "dev"}


class TestVersionIsSingleSourced:
    def test_package_and_pyproject_match_the_version_file(self):
        want = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        assert re.fullmatch(r"\d+\.\d+\.\d+", want)
        assert __version__ == want
        with open(REPO_ROOT / "task_server" / "pyproject.toml", "rb") as f:
            assert tomllib.load(f)["project"]["version"] == want


class TestServiceLog:
    def test_off_by_default(self):
        assert servicelog.redirect_from_env({}) is None

    def test_redirects_in_a_child(self, tmp_path):
        log = tmp_path / "deep" / "task.log"
        code = (
            "import sys\n"
            "from task_server import servicelog\n"
            "servicelog.redirect_from_env()\n"
            "print('hello', flush=True)\n"
            "print('oops', file=sys.stderr, flush=True)\n"
        )
        src = Path(__file__).resolve().parents[1] / "src"
        env = {**os.environ, "AHOY_LOG_FILE": str(log), "PYTHONPATH": str(src)}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=30, check=False)
        assert out.returncode == 0, out.stderr
        assert out.stdout == b"" and out.stderr == b""
        assert log.read_text().splitlines() == ["hello", "oops"]
        assert_private(log.parent, directory=True)
