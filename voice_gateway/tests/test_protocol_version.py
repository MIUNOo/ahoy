# SPDX-License-Identifier: AGPL-3.0-only
"""协议版本、服务版本、自己写日志（2026-12-06，docs/2026-12-06-Mac下载即用设计.md §2.6 / §6 / §7.5）。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tomllib
from pathlib import Path

import pytest
import websockets
from private_files import assert_private
from test_ws_server import FakeServerConn, FakeTasks
from websockets.asyncio.server import serve

from voice_gateway import __version__, buildinfo, protocol_version, servicelog, vad, ws_server
from voice_gateway.notifier import ReportBroker
from voice_gateway.protocol_version import (
    MIN_CLIENT_PROTOCOL,
    PROTOCOL,
    ClientApp,
    parse_client_app,
    server_info,
)
from voice_gateway.ws_server import AppClient, WsClientTooOld, WsConnection, _handle

REPO_ROOT = Path(__file__).resolve().parents[2]
VECTOR = json.loads((REPO_ROOT / "protocol" / "version.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True)
def _no_build_env(monkeypatch):
    monkeypatch.delenv(buildinfo.ENV_BUILD, raising=False)
    monkeypatch.delenv(buildinfo.ENV_VERSION, raising=False)


async def _handshake(hello: dict, token: str = "") -> WsConnection:
    conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", **hello})]))
    await conn.handshake(token)
    return conn


class TestSharedVectorFile:
    """``protocol/version.json`` 是两边的约定，Swift 的 ``ProtocolVersion`` 对着同一个文件测。"""

    def test_format(self):
        assert VECTOR["format"] == "ahoy-protocol-version"

    def test_constants_match(self):
        assert PROTOCOL == VECTOR["protocol"]
        assert MIN_CLIENT_PROTOCOL == VECTOR["min_client_protocol"]
        # 网关这一侧没有 min_server_protocol（那是 App 的常量），但它不能比网关现在的协议还高。
        assert VECTOR["min_server_protocol"] <= PROTOCOL

    def test_capabilities_server_has_exactly_the_example_keys(self, monkeypatch):
        example = VECTOR["capabilities_server_example"]
        info = server_info()
        assert set(info) == set(example)
        assert info["protocol"] == example["protocol"]
        assert info["min_client_protocol"] == example["min_client_protocol"]
        for key in ("version", "build"):
            assert isinstance(info[key], str) and info[key]
        assert info["build"] == example["build"] == "dev", "没设 AHOY_SERVICE_BUILD 就是 dev"
        monkeypatch.setenv(buildinfo.ENV_VERSION, example["version"])
        assert server_info() == example

    def test_hello_app_example_parses_round_trip(self):
        example = VECTOR["hello_app_example"]
        app = parse_client_app(example)
        assert app == ClientApp(version="0.1", build="188", protocol=1)
        assert app.as_dict() == example

    async def test_capabilities_frame_carries_server(self):
        fields = ws_server.capabilities_fields(True)
        assert set(fields) == {"capabilities", "cloud_speech", "server"}
        assert fields["server"] == server_info()
        assert fields["capabilities"] == ws_server.gateway_capabilities()
        fake = FakeServerConn()
        await WsConnection(fake).send_text("capabilities", **ws_server.capabilities_fields(False))
        [frame] = fake.text_frames
        assert set(frame["server"]) == set(VECTOR["capabilities_server_example"])
        assert frame["cloud_speech"] is False


class TestHelloApp:
    async def test_old_apps_send_no_app_and_are_protocol_zero(self):
        # TestFlight 182/188、现在的 Mac App：hello 里没有 app。
        conn = await _handshake({"token": "t", "platform": "ios"}, token="t")
        assert conn.app is None
        assert protocol_version.client_protocol(conn.app) == 0
        assert not protocol_version.client_too_old(conn.app)

    async def test_app_is_kept(self):
        conn = await _handshake({"app": {"version": "0.2", "build": "200", "protocol": 1}})
        assert conn.app == ClientApp("0.2", "200", 1)

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("0.1", None),
            (None, None),
            ([1], None),
            ({}, ClientApp(None, None, 0)),
            ({"protocol": True}, ClientApp(None, None, 0)),
            ({"protocol": -1}, ClientApp(None, None, 0)),
            ({"protocol": "1"}, ClientApp(None, None, 0)),
            ({"protocol": 10**9}, ClientApp(None, None, 0)),
            ({"version": "x" * 33, "build": "1 2", "protocol": 2}, ClientApp(None, None, 2)),
            ({"version": " 1.0 ", "build": "abc-1", "protocol": 3}, ClientApp("1.0", "abc-1", 3)),
        ],
    )
    def test_garbage_is_cleaned(self, raw, expected):
        assert parse_client_app(raw) == expected

    def test_newer_client_is_only_noted(self):
        assert protocol_version.client_newer(ClientApp("9", "9", PROTOCOL + 1))
        assert not protocol_version.client_newer(None)
        assert not protocol_version.client_too_old(ClientApp("9", "9", PROTOCOL + 1))


class TestNothingIsRefusedToday:
    """``MIN_CLIENT_PROTOCOL = 0``：今天谁都不拒。"""

    def test_min_is_zero(self):
        assert MIN_CLIENT_PROTOCOL == 0

    @pytest.mark.parametrize(
        "hello",
        [
            {"token": "t"},
            {"token": "t", "platform": "ios", "device_id": "8F0C2A4E-1B2C-4D5E-9F00-112233445566"},
            {"token": "t", "platform": "macos"},
            {"token": "t", "app": {"version": "0.1", "build": "188", "protocol": 0}},
            {"token": "t", "app": {"version": "0.1", "build": "188", "protocol": 1}},
            {"token": "t", "app": "junk"},
        ],
    )
    async def test_handshake_passes(self, hello):
        await _handshake(hello, token="t")

    async def test_old_status_row_is_unchanged(self):
        conn = await _handshake({"platform": "ios"})
        client = AppClient(conn, FakeTasks([]), ReportBroker())
        assert set(client.snapshot()) == {"peer", "platform", "agent_session_id", "connected_seconds"}


class TestTooOld:
    async def test_handshake_raises_after_the_token_check(self, monkeypatch):
        monkeypatch.setattr(protocol_version, "MIN_CLIENT_PROTOCOL", 2)
        with pytest.raises(WsClientTooOld):
            await _handshake({"token": "t", "app": {"version": "0.1", "protocol": 1}}, token="t")
        # token 不对时先说 token：没过鉴权的人不该知道认哪一版。
        with pytest.raises(ws_server.WsUnauthorized):
            await _handshake({"token": "x", "app": {"version": "0.1", "protocol": 1}}, token="t")
        # 没报 app 的老 App 第一阶段一律放行，不管最低版本是几。
        await _handshake({"token": "t"}, token="t")

    async def test_error_frame_then_close_4005_and_no_session(self, monkeypatch):
        ran = False

        async def never(_conn):
            nonlocal ran
            ran = True

        monkeypatch.setattr(protocol_version, "MIN_CLIENT_PROTOCOL", 2)
        monkeypatch.setattr(ws_server.settings, "ws_auth_token", "secret")
        monkeypatch.setattr(ws_server, "run_session", never)
        server = await serve(_handle, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        try:
            async with websockets.connect(url) as client:
                await client.send(
                    json.dumps({"type": "hello", "token": "secret", "lang": "en",
                                "app": {"version": "0.1", "build": "1", "protocol": 1}})
                )
                frame = json.loads(await asyncio.wait_for(client.recv(), 5))
                assert frame["type"] == "error"
                assert frame["code"] == "client_too_old"
                assert "update" in frame["message"].lower(), "按连接的语言说"
                with pytest.raises(websockets.ConnectionClosed):
                    await asyncio.wait_for(client.recv(), 5)
                assert client.close_code == 4005
        finally:
            server.close()
            await server.wait_closed()
        assert not ran


class TestStatus:
    async def test_row_carries_the_app_when_declared(self):
        conn = await _handshake({"platform": "ios", "app": {"version": "0.2", "build": "200", "protocol": 1}})
        client = AppClient(conn, FakeTasks([]), ReportBroker())
        row = client.snapshot()
        assert row["app"] == {"version": "0.2", "build": "200", "protocol": 1}

    def test_health_has_version_and_build(self, monkeypatch):
        health = ws_server.gateway_health()
        assert health["version"] == __version__
        assert health["build"] == "dev"
        monkeypatch.setenv(buildinfo.ENV_BUILD, "214")
        monkeypatch.setenv(buildinfo.ENV_VERSION, "0.9.0")
        health = ws_server.gateway_health()
        assert (health["version"], health["build"]) == ("0.9.0", "214")

    def test_unsafe_env_values_are_ignored(self, monkeypatch):
        monkeypatch.setenv(buildinfo.ENV_BUILD, "1; rm -rf /")
        monkeypatch.setenv(buildinfo.ENV_VERSION, "")
        assert buildinfo.service_info() == {"version": __version__, "build": "dev"}

    async def test_status_frame(self):
        fake = FakeServerConn()
        conn = WsConnection(fake)
        client = AppClient(conn, FakeTasks([]), ReportBroker())
        await client.send_status()
        [frame] = fake.text_frames
        assert frame["type"] == "status"
        assert frame["version"] == __version__ and frame["build"] == "dev"


class TestDocs:
    def test_protocol_table_mentions_the_new_fields(self):
        doc = ws_server.__doc__ or ""
        assert "app {version, build, protocol}" in doc
        assert "server {version, build, protocol, min_client_protocol}" in doc
        assert "client_too_old" in doc and "4005" in doc

    def test_client_too_old_is_translated(self):
        from voice_gateway.i18n import MESSAGES

        assert set(MESSAGES["client_too_old"]) == {"zh", "en"}


class TestVersionIsSingleSourced:
    """仓库根 ``VERSION`` 是唯一来源（§7.5）；``scripts/check-version.sh`` 在 CI 里查全部。"""

    def test_package_and_pyproject_match_the_version_file(self):
        want = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
        assert re.fullmatch(r"\d+\.\d+\.\d+", want)
        assert __version__ == want
        with open(REPO_ROOT / "voice_gateway" / "pyproject.toml", "rb") as f:
            assert tomllib.load(f)["project"]["version"] == want


class TestVadModelPath:
    def test_found_through_the_import_system(self, tmp_path, monkeypatch):
        # 一个只在 PYTHONPATH 上、不在 purelib 里的 silero_vad（打包后的运行时就是这样）。
        pkg = tmp_path / "silero_vad"
        (pkg / "data").mkdir(parents=True)
        # __init__ 一 import 就炸：找路径不许执行包代码（真包的 __init__ 会 import torch）。
        (pkg / "__init__.py").write_text("raise ImportError('must not be imported')\n")
        model = pkg / "data" / "silero_vad.onnx"
        model.write_bytes(b"onnx")
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.delitem(__import__("sys").modules, "silero_vad", raising=False)
        assert vad.default_model_path() == model

    def test_falls_back_to_purelib_when_the_package_is_missing(self, monkeypatch):
        import importlib.util
        import sysconfig

        monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
        assert vad.default_model_path() == (
            Path(sysconfig.get_paths()["purelib"]) / "silero_vad" / "data" / "silero_vad.onnx"
        )

    def test_real_venv_still_resolves_the_same_file(self):
        import sysconfig

        old = Path(sysconfig.get_paths()["purelib"]) / "silero_vad" / "data" / "silero_vad.onnx"
        if not old.is_file():
            pytest.skip("这个环境没装 silero-vad")
        assert vad.default_model_path().resolve() == old.resolve()


class TestServiceLog:
    def test_off_by_default(self):
        assert servicelog.redirect_from_env({}) is None
        assert servicelog.redirect_from_env({"AHOY_LOG_FILE": "  "}) is None

    def test_tilde_and_size(self):
        home = os.path.expanduser("~")
        env = {"AHOY_LOG_FILE": "~/Library/Logs/speech2agent/x.log", "AHOY_LOG_MAX_MB": "3"}
        assert servicelog.log_file_from_env(env) == Path(home) / "Library/Logs/speech2agent/x.log"
        assert servicelog.max_bytes_from_env(env) == 3 * 1024 * 1024
        assert servicelog.max_bytes_from_env({"AHOY_LOG_MAX_MB": "junk"}) == 10 * 1024 * 1024
        assert servicelog.max_bytes_from_env({"AHOY_LOG_MAX_MB": "0"}) == 10 * 1024 * 1024

    def test_rotation_keeps_three(self, tmp_path):
        log = tmp_path / "a.log"
        assert not servicelog.rotate_if_needed(log, 4)
        for i in range(1, 6):
            log.write_text(f"round{i}")
            assert servicelog.rotate_if_needed(log, 4)
        log.write_text("ok")
        assert not servicelog.rotate_if_needed(log, 4)
        assert (tmp_path / "a.log.1").read_text() == "round5"
        assert (tmp_path / "a.log.2").read_text() == "round4"
        assert (tmp_path / "a.log.3").read_text() == "round3"
        assert not (tmp_path / "a.log.4").exists()

    def test_redirects_fd_1_and_2_in_a_child(self, tmp_path):
        """真去 dup2 只能在子进程里做（pytest 自己占着 fd 1 / 2）。"""
        import subprocess
        import sys

        log = tmp_path / "logs" / "svc.log"
        log.parent.mkdir()
        log.write_bytes(b"x" * (2 * 1024 * 1024))  # 超了 1 MB：启动时先轮转
        code = (
            "import sys, os\n"
            "from voice_gateway import servicelog\n"
            "lf = servicelog.redirect_from_env()\n"
            "print('to-stdout', flush=True)\n"
            "print('to-stderr', file=sys.stderr, flush=True)\n"
            "os.write(1, b'raw-fd\\n')\n"
        )
        src = Path(__file__).resolve().parents[1] / "src"
        env = {**os.environ, "AHOY_LOG_FILE": str(log), "AHOY_LOG_MAX_MB": "1",
               "PYTHONPATH": str(src)}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, timeout=30, check=False)
        assert out.returncode == 0, out.stderr
        assert out.stdout == b"" and out.stderr == b""
        assert log.read_text().splitlines() == ["to-stdout", "to-stderr", "raw-fd"]
        assert (log.with_name("svc.log.1")).stat().st_size == 2 * 1024 * 1024
        assert_private(log)
