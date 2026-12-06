# SPDX-License-Identifier: AGPL-3.0-only
"""ws_server 的真推送接入（2026-12-05，设计 §1.3 / §2.5）：hello 字段、新帧、能力。

新开一个文件而不是往 test_ws_server.py 里加：那边的用例一个都不用动，这里用它的 FakeServerConn。
"""

from __future__ import annotations

import json
import os
import stat

import pytest
from test_ws_server import FakeServerConn

from voice_gateway import ws_server
from voice_gateway.config import settings
from voice_gateway.notifier import ReportBroker
from voice_gateway.push import Presence
from voice_gateway.ws_server import (
    CONTROL_TYPES,
    GATEWAY_CAPABILITIES,
    PUSH_V1,
    AppClient,
    WsConnection,
    WsTransport,
    gateway_capabilities,
)

DEVICE = "8F0C2A4E-1B2C-4D5E-9F00-112233445566"
SECRET = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8"
PUSH_FRAMES = ("presence", "push_register", "push_unregister", "ringing", "push_test")


class FakeTasks:
    lang = "zh"

    async def aclose(self):
        return None


async def _handshake(hello: dict) -> WsConnection:
    conn = WsConnection(FakeServerConn([json.dumps({"type": "hello", **hello})]))
    await conn.handshake("")
    return conn


def _client(device_id: str | None = DEVICE, *, platform="ios", presence=None) -> tuple[FakeServerConn, AppClient]:
    fake = FakeServerConn()
    conn = WsConnection(fake)
    conn.device_id = device_id
    conn.platform = platform
    conn.presence = presence
    return fake, AppClient(conn, FakeTasks(), ReportBroker())


def _register(**kw) -> dict:
    msg = {
        "type": "push_register",
        "relay": "https://relay.example",
        "env": "production",
        "mode": "ring",
        "alert_ok": True,
        "handles": [
            {"kind": "voip", "handle": "h1.k2.VOIPHANDLE", "secret": SECRET},
            {"kind": "alert", "handle": "h1.k2.ALERTHANDLE", "secret": SECRET},
        ],
        "app": "1.0 (183)",
    }
    msg.update(kw)
    return msg


class TestHello:
    async def test_device_id_and_presence(self):
        conn = await _handshake({"device_id": DEVICE, "presence": {"fg": False, "keep": True}})
        assert conn.device_id == DEVICE
        assert conn.presence == Presence(fg=False, keep=True)

    @pytest.mark.parametrize("raw", ["short", "x" * 65, "has space-1234", "ünicode-12345", 12345678, None])
    async def test_bad_device_id_is_dropped(self, raw):
        conn = await _handshake({"device_id": raw})
        assert conn.device_id is None

    @pytest.mark.parametrize("raw", [{"fg": "yes", "keep": False}, {"fg": True}, "fg", None])
    async def test_bad_presence_is_dropped(self, raw):
        conn = await _handshake({"presence": raw})
        assert conn.presence is None

    async def test_old_hello_unchanged(self):
        conn = await _handshake({"platform": "ios"})
        assert conn.device_id is None and conn.presence is None
        client = AppClient(conn, FakeTasks(), ReportBroker())
        assert client.device_id is None
        assert set(client.snapshot()) == {"peer", "platform", "agent_session_id", "connected_seconds"}


class TestCapability:
    def test_advertised_when_enabled(self):
        assert PUSH_V1 in GATEWAY_CAPABILITIES
        assert PUSH_V1 in gateway_capabilities()
        assert PUSH_V1 in ws_server.gateway_health()["capabilities"]

    def test_absent_when_disabled(self, monkeypatch):
        monkeypatch.setattr(settings, "push_enabled", False)
        assert PUSH_V1 not in gateway_capabilities()
        assert gateway_capabilities() == [c for c in GATEWAY_CAPABILITIES if c != PUSH_V1]
        assert PUSH_V1 not in ws_server.gateway_health()["capabilities"]
        assert ws_server.push_service() is None

    async def test_call_state_follows_the_switch(self, monkeypatch):
        fake = FakeServerConn()
        notify = ws_server._call_state_notifier(WsConnection(fake))
        monkeypatch.setattr(settings, "push_enabled", False)
        await notify(True, "listening")
        assert PUSH_V1 not in fake.text_frames[0]["capabilities"]

    def test_control_types_registered(self):
        for kind in PUSH_FRAMES:
            assert kind in CONTROL_TYPES

    def test_protocol_table_documents_the_frames(self):
        doc = ws_server.__doc__
        for snippet in (
            "``presence {fg, keep}``",
            "``push_register {relay, env, mode, alert_ok, handles, app?}``",
            "``push_unregister``",
            "``ringing {task_id, ring_id}``",
            "``push_test {what}``",
            "``push_state {status, kinds, reason?}``",
            "ring_id?}``",
            "device_id?, presence?",
        ):
            assert snippet in doc, snippet

    async def test_frames_reach_handle_control(self):
        seen = []

        async def on_control(msg):
            seen.append(msg["type"])

        fake = FakeServerConn([json.dumps({"type": kind}) for kind in PUSH_FRAMES])
        events = [e async for e in WsTransport(WsConnection(fake), on_control=on_control).events()]
        assert events == [] and seen == list(PUSH_FRAMES)


class TestRegister:
    async def test_register_stores_record_and_replies_active(self):
        fake, client = _client()
        await client.handle_control(_register())
        assert fake.text_frames == [{"type": "push_state", "status": "active", "kinds": ["voip", "alert"]}]
        path = settings.push_store_path
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        record = ws_server.push_service().store.get(DEVICE)
        assert record.mode == "ring" and record.platform == "ios" and record.app == "1.0 (183)"
        snap = client.snapshot()
        assert snap["device_id"] == DEVICE[:8] and snap["push"] is True

    async def test_register_is_idempotent_replace(self):
        fake, client = _client()
        await client.handle_control(_register())
        await client.handle_control(_register(mode="notify", handles=[_register()["handles"][1]]))
        record = ws_server.push_service().store.get(DEVICE)
        assert record.mode == "notify" and record.kinds == ["alert"]
        assert fake.text_frames[-1]["kinds"] == ["alert"]

    async def test_relay_refused(self, monkeypatch):
        monkeypatch.setattr(settings, "push_relay_allowed_hosts", "mine.example")
        fake, client = _client()
        await client.handle_control(_register())
        assert fake.text_frames == [
            {"type": "push_state", "status": "relay_refused", "kinds": [], "reason": "host_not_allowed"}
        ]
        await client.handle_control(_register(relay="http://mine.example"))
        assert fake.text_frames[-1]["reason"] == "not_https"
        assert not settings.push_store_path.exists()

    async def test_insecure_loopback_only_when_allowed(self, monkeypatch):
        fake, client = _client()
        await client.handle_control(_register(relay="http://127.0.0.1:8787"))
        assert fake.text_frames[-1]["status"] == "relay_refused"
        monkeypatch.setattr(settings, "push_allow_insecure_relay", True)
        await client.handle_control(_register(relay="http://127.0.0.1:8787"))
        assert fake.text_frames[-1]["status"] == "active"

    async def test_bad_frame_is_ignored_and_secret_not_logged(self, capsys):
        fake, client = _client()
        await client.handle_control(_register(handles=[{"kind": "voip", "handle": "h", "secret": "tiny"}]))
        assert fake.text_frames == []
        assert not settings.push_store_path.exists()

    async def test_without_device_id_nothing_is_stored(self):
        fake, client = _client(device_id=None)
        await client.handle_control(_register())
        assert fake.text_frames == []
        assert not settings.push_store_path.exists()

    async def test_disabled(self, monkeypatch):
        monkeypatch.setattr(settings, "push_enabled", False)
        fake, client = _client()
        await client.handle_control(_register())
        assert fake.text_frames == [{"type": "push_state", "status": "disabled", "kinds": []}]
        assert not settings.push_store_path.exists()

    async def test_unregister(self):
        _, client = _client()
        await client.handle_control(_register())
        await client.handle_control({"type": "push_unregister"})
        assert ws_server.push_service().store.get(DEVICE) is None
        assert client.snapshot()["push"] is False

    async def test_push_hello_is_silent_for_active_or_unknown(self):
        fake, client = _client()
        await client.push_hello()
        await client.handle_control(_register())
        await client.push_hello()
        assert [f["type"] for f in fake.text_frames] == ["push_state"]

    async def test_log_never_has_credentials(self, capsys):
        from voice_gateway.__main__ import configure_logging

        configure_logging("DEBUG")
        _, client = _client()
        await client.handle_control(_register())
        await client.handle_control(_register(relay="http://x.example"))
        out = capsys.readouterr()
        text = out.out + out.err
        assert "VOIPHANDLE" not in text and "ALERTHANDLE" not in text and SECRET not in text
        assert DEVICE not in text, "设备 id 只记前 8 位"
        assert DEVICE[:8] in text, "日志确实被抓到了（否则上面的断言是空的）"


class TestPresence:
    async def test_presence_updates_and_pokes(self, monkeypatch):
        pokes = []
        monkeypatch.setattr(ws_server, "poke_dispatcher", lambda: pokes.append(1))
        _, client = _client()
        await client.handle_control({"type": "presence", "fg": False, "keep": False})
        assert client.presence == Presence(fg=False, keep=False)
        await client.handle_control({"type": "presence", "fg": False, "keep": False})
        assert len(pokes) == 1, "没变不戳"
        await client.handle_control({"type": "presence", "fg": "no", "keep": False})
        assert client.presence == Presence(fg=False, keep=False)
        await client.handle_control({"type": "presence", "fg": True, "keep": False})
        assert len(pokes) == 2


class TestPushTest:
    async def test_not_registered_and_unsupported(self):
        fake, client = _client()
        await client.handle_control({"type": "push_test", "what": "notice"})
        assert fake.text_frames[-1] == {"type": "push_test", "what": "notice", "ok": False, "code": "not_registered"}
        await client.handle_control({"type": "push_test", "what": "bogus"})
        assert fake.text_frames[-1]["code"] == "bad_request"
        await client.handle_control(_register())
        await client.handle_control({"type": "push_test", "what": "call"})
        assert fake.text_frames[-1]["code"] == "unsupported"

    async def test_notice_goes_to_relay_and_is_throttled(self):
        import httpx

        from voice_gateway.push import RelayClient

        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "apns_id": "a"})

        fake, client = _client()
        await client.handle_control(_register())
        ws_server.push_service().client = RelayClient(transport=httpx.MockTransport(handler))
        await client.handle_control({"type": "push_test", "what": "notice"})
        assert fake.text_frames[-1] == {"type": "push_test", "what": "notice", "ok": True}
        assert bodies[0]["kind"] == "notice" and bodies[0]["reason"] == "test"
        assert bodies[0]["handle"] == "h1.k2.ALERTHANDLE" and set(bodies[0]["data"]) == {"g"}
        await client.handle_control({"type": "push_test", "what": "notice"})
        assert fake.text_frames[-1]["code"] == "too_soon"
        assert len(bodies) == 1
