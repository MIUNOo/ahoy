# SPDX-License-Identifier: AGPL-3.0-only
"""远程服务的 Python 版（``iroh_bridge``）：配置、私钥文件、状态文件、一条流的搬运、起停。

不碰网络、不需要 ``iroh`` 包：iroh 那一侧是假的，网关那一侧是本机的 TCP。token 全是假的。
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

import pytest

from private_files import assert_private, loosen
from voice_gateway import iroh_bridge as bridge
from voice_gateway.config import settings
from voice_gateway.iroh_bridge import BridgeConfig, ConfigError

DUMMY = "dummy-token-for-tests"
ID = "0123456789abcdef" * 4


class TestConfig:
    def test_defaults(self):
        assert BridgeConfig.from_values({"WS_AUTH_TOKEN": DUMMY}) == BridgeConfig("127.0.0.1", 8092, None)

    @pytest.mark.parametrize("token", [None, "", "   "])
    def test_no_token_no_service(self, token):
        with pytest.raises(ConfigError, match="WS_AUTH_TOKEN"):
            BridgeConfig.from_values({"WS_AUTH_TOKEN": token} if token is not None else {})

    @pytest.mark.parametrize("port", ["0", "65536", "-1", "80x", "８０９２"])
    def test_bad_port(self, port):
        with pytest.raises(ConfigError, match="WS_PORT") as caught:
            BridgeConfig.from_values({"WS_AUTH_TOKEN": DUMMY, "WS_PORT": port})
        assert DUMMY not in str(caught.value)

    def test_relay(self):
        values = {"WS_AUTH_TOKEN": DUMMY, "WS_PORT": "9000", "IROH_RELAY_URL": " https://relay.example.com "}
        assert BridgeConfig.from_values(values) == BridgeConfig("127.0.0.1", 9000, "https://relay.example.com")
        with pytest.raises(ConfigError, match="IROH_RELAY_URL") as caught:
            BridgeConfig.from_values(values | {"IROH_RELAY_URL": "https://me:hunter2@relay.example.com"})
        assert "hunter2" not in str(caught.value)

    def test_gateway_host(self):
        """BridgeConfig.gatewayHost：通配和回环 → 127.0.0.1，具体地址原样。"""
        for any_address in (None, "", "0.0.0.0", "::", "[::]", "localhost", "127.0.0.1", "127.0.1.1", "::1"):
            assert bridge.gateway_host(any_address) == "127.0.0.1", any_address
        assert bridge.gateway_host(" 192.168.1.20 ") == "192.168.1.20"

    def test_comes_from_the_same_settings_as_the_gateway(self, monkeypatch):
        for name, value in (("ws_auth_token", DUMMY), ("ws_host", "0.0.0.0"), ("ws_port", 9001),
                            ("iroh_relay_url", "https://relay.example.com")):
            monkeypatch.setattr(settings, name, value)
        assert bridge.config_from_settings() == BridgeConfig("127.0.0.1", 9001, "https://relay.example.com")


class TestKeyFile:
    def test_created_once_and_private(self, tmp_path):
        path = bridge.key_path(tmp_path)
        key = bridge.load_or_create_key(path)
        assert len(key) == 32 and path.read_bytes() == key
        assert_private(path)
        assert_private(path.parent, directory=True)
        assert [entry.name for entry in path.parent.iterdir()] == ["iroh.key"], "没有留下临时文件"
        assert bridge.load_or_create_key(path) == key
        assert bridge.load_or_create_key(bridge.key_path(tmp_path / "other")) != key

    def test_loosened_permissions_are_tightened_again(self, tmp_path):
        path = bridge.key_path(tmp_path)
        key = bridge.load_or_create_key(path)
        loosen(path)
        assert bridge.load_or_create_key(path) == key
        assert_private(path)

    def test_a_damaged_key_is_replaced(self, tmp_path):
        path = bridge.key_path(tmp_path)
        path.parent.mkdir(parents=True)
        path.write_bytes(b"short")
        assert len(bridge.load_or_create_key(path)) == 32

    def test_an_unreadable_key_is_not_replaced(self, tmp_path):
        """读不了不等于没有：重新生成的话，配过对的手机全得重扫。"""
        path = bridge.key_path(tmp_path)
        path.mkdir(parents=True)  # 读一个目录：各系统都是 OSError，又不是 FileNotFoundError
        with pytest.raises(OSError):
            bridge.load_or_create_key(path)
        assert path.is_dir()


def test_status_file_has_the_keys_of_the_swift_bridge(tmp_path):
    path = bridge.status_path(tmp_path)
    bridge.write_status(path, bridge.BridgeStatus(endpoint_id=ID, online=True))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"version", "endpoint_id", "relay_url", "home_relay", "online", "direct_addrs",
                         "updated_at", "pid", "error", "service_version", "service_build"}
    assert data["version"] == 1 and data["pid"] == os.getpid() and data["endpoint_id"] == ID


# ── 假的 iroh 流：手机那一头 ────────────────────────────


class FakeStream:
    """手机发来的（``feed``）和手机收到的（``got``）。``feed(None)`` = 手机关了写方向。"""

    def __init__(self):
        self.incoming: asyncio.Queue = asyncio.Queue()
        self.got = bytearray()
        self.finished = asyncio.Event()
        self.reset_code = None
        self.stop_code = None

    def send(self):
        return SimpleNamespace(write_all=self._write_all, finish=self._finish, reset=self._reset)

    def recv(self):
        return SimpleNamespace(read=self._read, stop=self._stop)

    def feed(self, item) -> None:
        self.incoming.put_nowait(item)

    async def _read(self, limit):
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item or b""

    async def _write_all(self, data):
        self.got += data

    async def _finish(self):
        self.finished.set()

    async def _reset(self, code):
        self.reset_code = code

    async def _stop(self, code):
        self.stop_code = code


@pytest.fixture
async def gateway():
    """本机 TCP：原样送回，对面关了写方向就关连接。"""
    seen = SimpleNamespace(port=0, eof=0, connections=0)

    async def echo(reader, writer):
        seen.connections += 1
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        seen.eof += 1
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    seen.port = server.sockets[0].getsockname()[1]
    yield seen
    server.close()


class TestPipe:
    async def test_both_directions_then_a_clean_end(self, gateway):
        stream = FakeStream()
        parts = [b"hello", os.urandom(200_000), b"bye"]
        for part in parts:
            stream.feed(part)
        stream.feed(None)
        await asyncio.wait_for(bridge.serve_stream(stream, "127.0.0.1", gateway.port, "phone"), 10)
        assert bytes(stream.got) == b"".join(parts)
        assert stream.finished.is_set() and stream.reset_code is None and stream.stop_code is None
        assert gateway.eof == 1

    async def test_the_phone_vanishing_closes_the_gateway_side(self, gateway):
        stream = FakeStream()
        stream.feed(b"hello")
        stream.feed(ConnectionError("lost"))
        await asyncio.wait_for(bridge.serve_stream(stream, "127.0.0.1", gateway.port, "phone"), 10)
        assert gateway.eof == 1

    async def test_the_gateway_closing_ends_the_stream_even_if_the_phone_says_nothing(self):
        async def hang_up(reader, writer):
            writer.write(b"closing")
            writer.close()

        server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        stream = FakeStream()
        await asyncio.wait_for(bridge.pipe(reader, writer, stream, linger=0.05), 10)
        server.close()
        assert bytes(stream.got) == b"closing" and stream.finished.is_set()
        assert stream.stop_code == 1

    async def test_no_gateway_resets_the_stream(self, unused_port):
        stream = FakeStream()
        await asyncio.wait_for(bridge.serve_stream(stream, "127.0.0.1", unused_port, "phone"), 10)
        assert stream.reset_code == 2

    async def test_cancelling_leaves_nothing_open(self, gateway):
        stream = FakeStream()
        task = asyncio.create_task(bridge.serve_stream(stream, "127.0.0.1", gateway.port, "phone"))
        while not gateway.connections:
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        while not gateway.eof:
            await asyncio.sleep(0.01)


@pytest.fixture
def unused_port():
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ── 整个桥，iroh 是假的 ─────────────────────────────────


class Named:
    def __init__(self, text):
        self.text = text

    def __str__(self):
        return self.text

    def fmt_short(self):
        return self.text[:10]


def fake_iroh(stream):
    """一次连接、一条流；之后 ``accept_*`` 一直等着。"""
    seen = SimpleNamespace(options=None, closed=False, relays=None)
    forever = asyncio.Event()

    def once(value):
        items = [value]

        async def take():
            if items:
                return items.pop()
            await forever.wait()

        return take

    async def give(value):
        return value

    connection = SimpleNamespace(remote_id=lambda: Named("f" * 64), accept_bi=once(stream))
    accepting = SimpleNamespace(connect=lambda: give(connection))
    incoming = SimpleNamespace(accept=lambda: give(accepting))
    address = SimpleNamespace(relay_url=lambda: "https://home.relay./", direct_addresses=lambda: ["192.168.1.20:1"])

    async def close():
        seen.closed = True

    async def nothing():
        return None

    endpoint = SimpleNamespace(
        id=lambda: Named(ID), addr=lambda: address, online=nothing, accept_next=once(incoming), close=close,
        watch_addr=lambda callback: SimpleNamespace(stop=nothing),
    )

    async def bind(options):
        seen.options = options
        return endpoint

    def custom(urls):
        seen.relays = urls
        return "custom"

    seen.module = SimpleNamespace(
        AddrChangeCallback=object, EndpointOptions=lambda **options: options, preset_n0=lambda: "n0",
        Endpoint=SimpleNamespace(bind=bind),
        RelayMode=SimpleNamespace(default_mode=lambda: "default", custom_from_urls=custom),
    )
    return seen


async def test_the_bridge_serves_a_phone_and_stops_cleanly(gateway, tmp_path):
    stream = FakeStream()
    iroh = fake_iroh(stream)
    status_file = bridge.status_path(tmp_path)
    key = bytes(range(32))
    config = BridgeConfig("127.0.0.1", gateway.port, "https://relay.example.com")
    stop = asyncio.Event()
    running = asyncio.create_task(bridge.Bridge(iroh.module, config, key, status_file).run(stop))
    stream.feed(b"through the bridge")
    stream.feed(None)
    await asyncio.wait_for(stream.finished.wait(), 10)
    assert bytes(stream.got) == b"through the bridge"
    assert iroh.options["alpns"] == [b"speech2agent/1"] and iroh.options["secret_key"] == key
    assert iroh.relays == ["https://relay.example.com"]
    status = json.loads(status_file.read_text(encoding="utf-8"))
    assert status["online"] is True and status["endpoint_id"] == ID and status["relay_url"] == config.relay_url
    assert key.hex() not in status_file.read_text(encoding="utf-8")

    stop.set()
    await asyncio.wait_for(running, 10)
    assert iroh.closed
    assert json.loads(status_file.read_text(encoding="utf-8"))["online"] is False


def test_main_without_a_token_says_why_and_does_not_start(monkeypatch, tmp_path):
    monkeypatch.setenv("SPEECH2AGENT_ROOT", str(tmp_path))
    monkeypatch.delenv("AHOY_LOG_FILE", raising=False)
    monkeypatch.setattr(settings, "ws_auth_token", "")
    monkeypatch.setattr("voice_gateway.__main__.configure_logging", lambda level: None)
    assert bridge.main() == bridge.EXIT_NOT_CONFIGURED
    status = json.loads(bridge.status_path(tmp_path).read_text(encoding="utf-8"))
    assert "WS_AUTH_TOKEN" in status["error"] and status["endpoint_id"] == ""
    assert not bridge.key_path(tmp_path).exists()
